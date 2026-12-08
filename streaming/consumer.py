# -*- coding: utf-8 -*-
"""
Streaming consumer utilities for the Financial-RAG pipeline.
This module focuses solely on consuming messages from the main streaming topic.
It delegates dead-letter handling to the `producer` module.
"""

import json
import os
import sys
from datetime import datetime, timezone
from typing import Any, cast

from pydantic import ValidationError

from collectors.contracts.news import NEWS_SCHEMA_VERSION, NewsEnvelope

# ----------------------------------------------------------------------
# Kafka fallback classes
# ----------------------------------------------------------------------
class KafkaConsumerFallback:
    def __init__(self, *args, **kwargs) -> None:
        raise RuntimeError("kafka-python is required for consumer execution")

    def __iter__(self):
        return iter(())

    def commit(self) -> None:
        return None

    def close(self) -> None:
        return None

# ----------------------------------------------------------------------
# Kafka imports (fallbacks)
# ----------------------------------------------------------------------
try:
    from kafka import KafkaConsumer as KafkaConsumerType
except ImportError:  # pragma: no cover
    KafkaConsumerType = KafkaConsumerFallback

KafkaConsumer = KafkaConsumerType

# ----------------------------------------------------------------------
# Project imports
# ----------------------------------------------------------------------
from tools.utils import (
    KAFKA_BOOTSTRAP_SERVERS,
    KAFKA_TOPIC,
    insert_raw_message,
    store_embedding,
    logger,
)
import embedding.embedder as _embedder
from knowledge_graph.graph_store import store_graph_entities

# ----------------------------------------------------------------------
# Configuration constants
# ----------------------------------------------------------------------
KAFKA_GROUP_ID = os.getenv("KAFKA_GROUP_ID")
KAFKA_DLT_TOPIC = os.getenv("KAFKA_DLT_TOPIC") or f"{KAFKA_TOPIC}.dlt"

# ----------------------------------------------------------------------
# Helper functions
# ----------------------------------------------------------------------
class ConsumerError(ValueError):
    """Raised when a consumer message is malformed or cannot be processed."""

class DLTQueueError(RuntimeError):
    """Raised when a message cannot be routed to the dead-letter topic."""

def _deserialize_message(value: bytes | None) -> dict[str, Any] | None:
    if value is None:
        return None
    return cast(dict[str, Any], json.loads(value.decode("utf-8")))

def _is_valid_payload(payload: Any) -> bool:
    if not isinstance(payload, dict):
        return False
    if payload.get("schema_version") == NEWS_SCHEMA_VERSION:
        try:
            env = NewsEnvelope.model_validate(payload)
            return env.verify_source_hash()
        except (ValidationError, ValueError):
            return False
    required_fields = ("raw_payload", "fetched_at", "source_hash")
    return all(isinstance(payload.get(field), str) and payload.get(field) for field in required_fields)


def _normalize_event_payload(payload: Any) -> dict[str, Any]:
    """Normalize either a canonical `NewsEnvelope` (`news.v1`) or legacy Kafka dict."""
    if not isinstance(payload, dict):
        raise ConsumerError("invalid_kafka_payload")

    if payload.get("schema_version") == NEWS_SCHEMA_VERSION:
        try:
            envelope = NewsEnvelope.model_validate(payload)
        except (ValidationError, ValueError) as exc:
            raise ConsumerError(f"invalid_news_envelope: {exc}") from exc
        if not envelope.verify_source_hash():
            raise ConsumerError("invalid_news_envelope_source_hash")
        free_text = (
            f"{envelope.headline}\n\n{envelope.body}".strip()
            if envelope.body.strip()
            else envelope.headline
        )
        return {
            "raw_payload": envelope.to_canonical_bytes().decode("utf-8"),
            "fetched_at": envelope.ingested_at_utc.isoformat(),
            "published_at": envelope.published_at_utc.isoformat(),
            "source_hash": envelope.source_hash,
            "free_text": free_text,
        }

    if not _is_valid_payload(payload):
        raise ConsumerError("invalid_kafka_payload")
    return cast(dict[str, Any], payload)

# ----------------------------------------------------------------------
# Dynamic call helper - routes to compatibility stub when patched in tests
# ----------------------------------------------------------------------
def _call(func_name: str, *args, **kwargs):
    """Route function calls to the compatibility stub module if it exists."""
    try:
        import importlib
        stub = importlib.import_module("kafka_consumer_stub")
        if hasattr(stub, func_name):
            return getattr(stub, func_name)(*args, **kwargs)
    except Exception:
        pass
    return globals()[func_name](*args, **kwargs)

# ----------------------------------------------------------------------
# Import producer utilities for dead-letter handling
# ----------------------------------------------------------------------
from .producer import _producer, send_to_dlt

# ----------------------------------------------------------------------
# Core ingestion logic
# ----------------------------------------------------------------------
def store_raw(
    raw_payload: str, fetched_at: datetime, payload_hash: str
) -> None:
    insert_raw_message(
        raw_payload=raw_payload,
        fetched_at=fetched_at,
        payload_hash=payload_hash,
    )

def process_message(payload: Any) -> dict[str, Any]:
    return _normalize_event_payload(payload)

def ingest_message(
    payload: Any, *, producer: Any | None = None
) -> bool:
    try:
        normalized_payload = process_message(payload)
    except ConsumerError as exc:
        _call(
            "send_to_dlt",
            producer,
            message=None,
            payload=payload,
            reason="invalid_kafka_payload",
            error=str(exc),
        )
        return False
    try:
        _call(
            "store_raw",
            raw_payload=normalized_payload["raw_payload"],
            fetched_at=datetime.fromisoformat(normalized_payload["fetched_at"]),
            payload_hash=normalized_payload["source_hash"],
        )
        return True
    except Exception as exc:
        _call(
            "send_to_dlt",
            producer,
            message=None,
            payload=payload,
            reason="consumer_message_failed",
            error=str(exc),
        )
        return False


def process_streaming_event(
    payload: Any,
    *,
    dlt_producer: Any | None = None,
    graph_driver: Any | None = None,
    graph_data: dict[str, Any] | None = None,
    skip_embedding: bool = False,
) -> bool:
    """Process a single event payload end-to-end: validation, raw storage, embedding, and graph MERGE."""
    try:
        normalized = _normalize_event_payload(payload)
    except ConsumerError as exc:
        _call(
            "send_to_dlt",
            dlt_producer,
            message=None,
            payload=payload,
            reason="invalid_kafka_payload",
            error=str(exc),
        )
        return False

    try:
        # 1. Store raw payload
        _call(
            "store_raw",
            raw_payload=normalized["raw_payload"],
            fetched_at=datetime.fromisoformat(normalized["fetched_at"]),
            payload_hash=normalized["source_hash"],
        )

        # 2. Extract free-text for embedding and graph extraction
        published_at = normalized.get("published_at") or normalized.get("fetched_at")
        if isinstance(normalized.get("free_text"), str) and normalized["free_text"].strip():
            free_text = normalized["free_text"]
        else:
            try:
                data = json.loads(normalized["raw_payload"])
                text_parts = []
                if "title" in data and data["title"]:
                    text_parts.append(data["title"])
                if "headline" in data and data["headline"]:
                    text_parts.append(data["headline"])
                if "summary" in data and data["summary"]:
                    text_parts.append(data["summary"])
                if "body" in data and data["body"]:
                    text_parts.append(data["body"])
                if "content" in data and data["content"]:
                    text_parts.append(data["content"])
                if isinstance(data, dict) and data.get("published_at"):
                    published_at = data.get("published_at")
                free_text = " ".join(text_parts) if text_parts else normalized["raw_payload"]
            except Exception:
                free_text = normalized["raw_payload"]

        # 3. Embedding storage
        if not skip_embedding:
            try:
                vector = _embedder.validate_embedding_vectors(_embedder.embed_texts([free_text]))[0]
                store_embedding(normalized["source_hash"], vector)
            except (_embedder.EmbedderUnavailableError, _embedder.InvalidEmbeddingError):
                raise
            except Exception as exc:
                logger.warning("Embedding generation skipped or failed: %s", exc)

        # 4. Extract and store graph entities via idempotent MERGE with source_type and PiT provenance
        store_graph_entities(
            source_hash=normalized["source_hash"],
            text=free_text,
            graph_data=graph_data,
            driver=graph_driver,
            published_at=str(published_at) if published_at else None,
            source_type="news",
        )
        return True
    except Exception as exc:
        _call(
            "send_to_dlt",
            dlt_producer,
            message=None,
            payload=payload,
            reason="consumer_message_failed",
            error=str(exc),
        )
        return False

# ----------------------------------------------------------------------
# Consumer execution entry point
# ----------------------------------------------------------------------
def run_consumer() -> None:
    _embedder.verify_embedder_ready(raise_on_error=True)
    dlt_producer = _producer()
    consumer = KafkaConsumer(
        KAFKA_TOPIC,
        bootstrap_servers=KAFKA_BOOTSTRAP_SERVERS,
        group_id=KAFKA_GROUP_ID,
        auto_offset_reset="earliest",
        enable_auto_commit=False,
        value_deserializer=_deserialize_message,
    )

    logger.info(
        json.dumps(
            {
                "event": "consumer_started",
                "topic": KAFKA_TOPIC,
                "group_id": KAFKA_GROUP_ID,
            }
        )
    )

    try:
        for message in consumer:
            payload = message.value
            if payload is None:
                consumer.commit()
                continue

            process_streaming_event(payload, dlt_producer=dlt_producer)
            consumer.commit()
    finally:
        consumer.close()
        dlt_producer.close()

if __name__ == "__main__":
    try:
        run_consumer()
    except KeyboardInterrupt:
        sys.exit(0)
