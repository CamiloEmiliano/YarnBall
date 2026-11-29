# graph/memgraph_consumer.py
# -*- coding: utf-8 -*-
"""Standalone Kafka consumer worker for Memgraph entity & relationship extraction.

Continuously consumes news messages from the Kafka topic and runs LLM-driven
entity/relationship extraction to build the knowledge graph in Memgraph.
Runs with its own dedicated consumer group so it can scale and operate
independently of raw PostgreSQL ingestion.
"""

import json
import os
import sys
from datetime import datetime
from typing import Any

# Fallback class when kafka-python is not installed in local environment
class KafkaConsumerFallback:
    def __init__(self, *args, **kwargs) -> None:
        raise RuntimeError("kafka-python is required for consumer execution")

    def __iter__(self):
        return iter(())

    def commit(self) -> None:
        return None

    def close(self) -> None:
        return None

try:
    from kafka import KafkaConsumer as KafkaConsumerType
except ImportError:
    KafkaConsumerType = KafkaConsumerFallback

KafkaConsumer = KafkaConsumerType

from tools.utils import KAFKA_BOOTSTRAP_SERVERS, KAFKA_TOPIC, logger
from .graph_store import GraphExtractionError, store_graph_entities
from streaming.producer import send_to_dlt, get_producer

# Dedicated consumer group for Memgraph to allow independent scaling & offset tracking
KAFKA_MEMGRAPH_GROUP_ID = os.getenv("KAFKA_MEMGRAPH_GROUP_ID", "").strip() or (
    f"{os.getenv('KAFKA_GROUP_ID', '').strip()}-memgraph"
    if os.getenv("KAFKA_GROUP_ID", "").strip()
    else ""
)


def _deserialize_message(value: bytes | None) -> dict[str, Any] | None:
    if value is None:
        return None
    try:
        parsed = json.loads(value.decode("utf-8"))
        if isinstance(parsed, dict):
            return parsed
        return {"__malformed__": True, "raw": repr(value)}
    except Exception as exc:
        logger.warning("Malformed message in deserializer: %s", exc)
        return {"__malformed__": True, "raw": repr(value), "error": str(exc)}


def process_graph_message(payload: dict[str, Any]) -> bool:
    """Extract raw payload text and persist entities/relations to Memgraph."""
    if payload.get("__malformed__"):
        logger.warning("Skipping malformed message payload: %s", payload)
        return False

    source_hash = payload.get("source_hash")
    raw_payload = payload.get("raw_payload")

    if not source_hash or not raw_payload:
        logger.warning("Skipping malformed payload in Memgraph consumer: %s", payload)
        return False

    # Extract text content and publication timestamp
    published_at = payload.get("published_at") or payload.get("fetched_at")
    try:
        data = json.loads(raw_payload) if isinstance(raw_payload, str) else raw_payload
        text_parts = []
        if isinstance(data, dict):
            if data.get("title"):
                text_parts.append(data["title"])
            if data.get("summary"):
                text_parts.append(data["summary"])
            if not published_at and data.get("published_at"):
                published_at = data.get("published_at")
        free_text = " ".join(text_parts) if text_parts else str(raw_payload)
    except Exception:
        free_text = str(raw_payload)

    store_graph_entities(
        source_hash,
        free_text,
        published_at=str(published_at) if published_at else None,
        source_type="news",
    )
    return True


def dispatch_memgraph_message(
    payload: dict[str, Any] | None,
    producer: Any = None,
    message: Any = None,
) -> str:
    """Process a single Kafka message payload and route failures to the Dead-Letter Topic."""
    if payload is None:
        return "skipped_empty"

    if payload.get("__malformed__"):
        send_to_dlt(
            producer=producer,
            message=message,
            payload=payload,
            reason="malformed_json_deserialization",
            error=payload.get("error"),
        )
        return "dlt_malformed"

    try:
        success = process_graph_message(payload)
        if success:
            logger.info(
                "Extracted and stored Memgraph entities for source_hash: %s",
                payload.get("source_hash"),
            )
            return "processed"
        send_to_dlt(
            producer=producer,
            message=message,
            payload=payload,
            reason="missing_required_fields",
            error="Missing source_hash or raw_payload",
        )
        return "dlt_missing_fields"
    except GraphExtractionError as exc:
        logger.error(
            "LLM graph extraction quarantined for %s: %s",
            payload.get("source_hash"),
            exc,
        )
        send_to_dlt(
            producer=producer,
            message=message,
            payload=payload,
            reason="llm_extraction_failed",
            error=str(exc),
        )
        return "dlt_extraction_failed"
    except Exception as exc:
        logger.error(
            "Failed to process/store graph entities for %s: %s",
            payload.get("source_hash"),
            exc,
        )
        send_to_dlt(
            producer=producer,
            message=message,
            payload=payload,
            reason="memgraph_processing_exception",
            error=str(exc),
        )
        return "dlt_processing_error"


def run_memgraph_consumer() -> None:
    """Continuously consume messages from Kafka and persist extracted entities to Memgraph."""
    consumer = KafkaConsumer(
        KAFKA_TOPIC,
        bootstrap_servers=KAFKA_BOOTSTRAP_SERVERS,
        group_id=KAFKA_MEMGRAPH_GROUP_ID,
        auto_offset_reset="earliest",
        enable_auto_commit=False,
        value_deserializer=_deserialize_message,
    )

    try:
        producer = get_producer()
    except Exception as e:
        logger.warning("Could not initialize producer for DLT fallback: %s", e)
        producer = None

    logger.info(
        "Memgraph standalone consumer started (group: %s, topic: %s)",
        KAFKA_MEMGRAPH_GROUP_ID,
        KAFKA_TOPIC,
    )

    try:
        for message in consumer:
            dispatch_memgraph_message(
                message.value,
                producer=producer,
                message=message,
            )
            consumer.commit()
    finally:
        consumer.close()
        logger.info("Memgraph consumer shut down")


if __name__ == "__main__":
    try:
        run_memgraph_consumer()
    except KeyboardInterrupt:
        sys.exit(0)
