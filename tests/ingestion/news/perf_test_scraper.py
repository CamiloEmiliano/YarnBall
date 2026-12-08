# tests/ingestion/news/perf_test_scraper.py
# -*- coding: utf-8 -*-
"""
Offline throughput benchmark for Zone B `process_scraping_message` using staged `NewsEnvelope` drops.
"""

from __future__ import annotations

import os
from pathlib import Path
import time
from typing import List

from collectors.contracts.news import NewsEnvelope
from ingestion.news import load_staged_news_envelopes, process_scraping_message

MAX_RECORDS = int(os.getenv("PERF_MAX_RECORDS", "10"))


def run_offline_benchmark(manifest_path: Path) -> None:
    envelopes: List[NewsEnvelope] = list(load_staged_news_envelopes(manifest_path))[:MAX_RECORDS]
    start = time.time()
    success = 0
    for env in envelopes:
        if process_scraping_message(env.model_dump(mode="json")):
            success += 1
    elapsed = time.time() - start
    print(f"Processed {success}/{len(envelopes)} staged NewsEnvelopes in {elapsed:.2f}s")


if __name__ == "__main__":
    manifest_env = os.getenv("NEWS_STAGING_MANIFEST")
    if not manifest_env:
        print("Set NEWS_STAGING_MANIFEST to a staged collectors.news manifest.json path.")
    else:
        run_offline_benchmark(Path(manifest_env))
