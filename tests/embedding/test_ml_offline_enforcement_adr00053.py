"""Unit tests for Zone B ML offline enforcement & .gitignore env-split guardrails (ADR-00053 Stage 5b-1)."""

from __future__ import annotations

from pathlib import Path
import subprocess
import types
from typing import Any, Dict, List
from unittest.mock import patch

import pytest

import embedding.embedder as embedder
import embedding.reranker as reranker


REPO_ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture(autouse=True)
def _clean_offline_env(monkeypatch: pytest.MonkeyPatch) -> Any:
    embedder.reset_embedder_cache()
    reranker.reset_reranker_cache()
    for key in (
        "HF_HUB_OFFLINE",
        "TRANSFORMERS_OFFLINE",
        "YARNBALL_EMBEDDER_MOCK",
        "YARNBALL_RERANKER_MOCK",
    ):
        monkeypatch.delenv(key, raising=False)
    yield
    embedder.reset_embedder_cache()
    reranker.reset_reranker_cache()


def test_is_hf_offline_enabled_respects_env_and_explicit_overrides(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert embedder.is_hf_offline_enabled() is False
    assert reranker.is_hf_offline_enabled() is False

    monkeypatch.setenv("HF_HUB_OFFLINE", "1")
    assert embedder.is_hf_offline_enabled() is True
    assert reranker.is_hf_offline_enabled() is True
    assert embedder.is_hf_offline_enabled(local_files_only=False) is False
    assert reranker.is_hf_offline_enabled(local_files_only=False) is False

    monkeypatch.delenv("HF_HUB_OFFLINE")
    monkeypatch.setenv("TRANSFORMERS_OFFLINE", "true")
    assert embedder.is_hf_offline_enabled() is True
    assert reranker.is_hf_offline_enabled() is True

    monkeypatch.delenv("TRANSFORMERS_OFFLINE")
    assert embedder.is_hf_offline_enabled(local_files_only=True) is True
    assert reranker.is_hf_offline_enabled(local_files_only=True) is True


def test_reranker_enforces_local_files_only_under_hf_hub_offline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured_calls: List[Dict[str, Any]] = []

    class _FakeCrossEncoder:
        def __init__(self, model_name: str, **kwargs: Any) -> None:
            captured_calls.append({"model_name": model_name, **kwargs})

        def predict(self, pairs: Any) -> List[float]:
            return [0.75 for _ in pairs]

    fake_st = types.ModuleType("sentence_transformers")
    setattr(fake_st, "CrossEncoder", _FakeCrossEncoder)

    monkeypatch.setenv("HF_HUB_OFFLINE", "1")
    with patch.dict("sys.modules", {"sentence_transformers": fake_st}):
        rr = reranker.get_reranker("BAAI/bge-reranker-v2-m3", allow_mock=False, device="cpu")
        scores = rr.score_pairs("supply disruption", ["wafer fab outage"])
        assert scores == [0.75]

    assert len(captured_calls) == 1
    assert captured_calls[0]["model_name"] == "BAAI/bge-reranker-v2-m3"
    assert captured_calls[0]["device"] == "cpu"
    assert captured_calls[0]["local_files_only"] is True


def test_reranker_fails_fast_when_offline_cache_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _OfflineMissingCrossEncoder:
        def __init__(self, model_name: str, **kwargs: Any) -> None:
            assert kwargs.get("local_files_only") is True
            raise OSError("LocalEntryNotFoundError: weights not cached locally")

    fake_st = types.ModuleType("sentence_transformers")
    setattr(fake_st, "CrossEncoder", _OfflineMissingCrossEncoder)

    monkeypatch.setenv("TRANSFORMERS_OFFLINE", "1")
    with patch.dict("sys.modules", {"sentence_transformers": fake_st}):
        rr = reranker.get_reranker("BAAI/bge-reranker-v2-m3", allow_mock=False)
        with pytest.raises(reranker.RerankerUnavailableError, match="local_files_only=True"):
            rr.score_pairs("query", ["passage"])


def test_embedder_enforces_local_files_only_under_hf_hub_offline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured_calls: List[Dict[str, Any]] = []

    class _FakeSentenceTransformer:
        def __init__(self, model_name: str, **kwargs: Any) -> None:
            captured_calls.append({"model_name": model_name, **kwargs})

        def encode(self, texts: Any, normalize_embeddings: bool = True) -> List[List[float]]:
            del normalize_embeddings
            return [[0.5, 0.5, 0.5, 0.5] for _ in texts]

    fake_st = types.ModuleType("sentence_transformers")
    setattr(fake_st, "SentenceTransformer", _FakeSentenceTransformer)

    monkeypatch.setenv("HF_HUB_OFFLINE", "1")
    with patch.dict("sys.modules", {"sentence_transformers": fake_st}):
        model = embedder.get_embedder_model(
            allow_mock=False,
            model_name="sentence-transformers/all-mpnet-base-v2",
        )
        assert model is not None

    assert len(captured_calls) == 1
    assert captured_calls[0]["model_name"] == "sentence-transformers/all-mpnet-base-v2"
    assert captured_calls[0]["local_files_only"] is True


def test_embedder_fails_fast_when_offline_cache_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _OfflineMissingST:
        def __init__(self, model_name: str, **kwargs: Any) -> None:
            assert kwargs.get("local_files_only") is True
            raise OSError("LocalEntryNotFoundError: weights not cached locally")

    fake_st = types.ModuleType("sentence_transformers")
    setattr(fake_st, "SentenceTransformer", _OfflineMissingST)

    monkeypatch.setenv("HF_HUB_OFFLINE", "1")
    with patch.dict("sys.modules", {"sentence_transformers": fake_st}):
        with pytest.raises(embedder.EmbedderUnavailableError, match="local_files_only=True"):
            embedder.get_embedder_model(
                allow_mock=False,
                model_name="sentence-transformers/all-mpnet-base-v2",
            )


def test_gitignore_blocks_scoped_env_files_staging_drop_and_models_cache() -> None:
    """Verify `.gitignore` prevents staging `.env.core`, `.env.ingest`, `staging_drop/`, and `models_cache/`."""
    paths = (
        ".env",
        ".env.core",
        ".env.ingest",
        "staging_drop/market/manifest.json",
        "models_cache/bge-reranker-v2-m3/model.onnx",
    )
    for rel_path in paths:
        proc = subprocess.run(
            ["git", "check-ignore", "-q", rel_path],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, f"Expected .gitignore to ignore {rel_path!r}"
