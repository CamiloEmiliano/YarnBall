"""Cross-repo contract tests: Zone A `collectors.news.FinnhubNewsClient` -> Zone B diode (ADR-00053 Stage 5a-news-3)."""

from __future__ import annotations

from datetime import datetime, timezone
import json
import unittest
from unittest.mock import MagicMock, patch

from collectors.contracts.kafka import InMemoryPublisher
from collectors.news import (
    FinnhubNewsClient,
    FinnhubTokenBucket,
    publish_news_to_kafka,
)
from ingestion.news.diode_reader import parse_kafka_news_envelope
from streaming.consumer import process_streaming_event


class FinnhubDiodeContractTests(unittest.TestCase):
    def setUp(self) -> None:
        self.maxDiff = None

    def test_finnhub_token_bucket_rate_ceiling(self) -> None:
        bucket = FinnhubTokenBucket()
        self.assertAlmostEqual(bucket.capacity, 60.0)
        self.assertAlmostEqual(bucket.refill_rate, 1.0)

    def test_zone_a_finnhub_client_to_zone_b_kafka_consumer_roundtrip(self) -> None:
        mock_payload = [
            {
                "id": 4201,
                "headline": "AAPL secures 2nm wafer capacity",
                "url": "https://example.com/aapl",
                "summary": "Multi-year packaging and wafer supply commitment signed.",
                "datetime": 1773151200,
                "related": "AAPL,TSM",
            },
            "not-a-dict",
        ]
        client = FinnhubNewsClient(
            api_key="test_key",
            http_get=lambda _u, _p, _t: mock_payload,
        )
        as_of = datetime(2026, 3, 10, 15, 0, 0, tzinfo=timezone.utc)
        envelopes = client.fetch_company_news("AAPL", lookback_days=7, as_of_utc=as_of)
        self.assertEqual(len(envelopes), 1)

        publisher = InMemoryPublisher()
        messages = publish_news_to_kafka(envelopes, publisher)
        self.assertEqual(len(messages), 1)
        self.assertEqual(messages[0].topic, "financial_news_raw")

        # Zone B verifies and ingests the framed Kafka NewsEnvelope offline
        parsed_env = parse_kafka_news_envelope(messages[0].value)
        self.assertEqual(parsed_env.source_hash, envelopes[0].source_hash)
        self.assertEqual(parsed_env.tickers, ("AAPL", "TSM"))

        payload_dict = json.loads(messages[0].value.decode("utf-8"))
        with (
            patch("streaming.consumer.store_raw") as mock_store_raw,
            patch("streaming.consumer.store_graph_entities") as mock_store_graph,
        ):
            ok = process_streaming_event(payload_dict, dlt_producer=MagicMock(), skip_embedding=True)

        self.assertTrue(ok)
        mock_store_raw.assert_called_once()
        mock_store_graph.assert_called_once()
        self.assertEqual(mock_store_raw.call_args.kwargs["payload_hash"], parsed_env.source_hash)


if __name__ == "__main__":
    unittest.main()
