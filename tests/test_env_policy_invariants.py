"""Automated enforcement of `.agents/rules/env_policy.md`.

Verifies that:
1. No tracked Python source file passes a non-empty string literal fallback to
   `os.getenv(...)` / `os.environ.get(...)` for protected environment-defining keys.
2. `.env.example` uses angle-bracket `<placeholder>` values for all protected keys.
3. `embedding.reranker.require_env` fails fast when a required env var is unset.
"""

from __future__ import annotations

import ast
from pathlib import Path
from typing import List

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[1]

PACKAGE_ROOTS = (
    "contagion",
    "curation",
    "embedding",
    "explorer",
    "ingestion",
    "knowledge_graph",
    "ontology",
    "retrieval",
    "sft_pipeline",
    "streaming",
    "synthesis",
    "tools",
    "universe",
)

PROTECTED_ENV_SUFFIXES = (
    "_MODEL",
    "_MODEL_NAME",
    "_MODEL_TAG",
    "_URL",
    "_API_BASE",
    "_HOST",
    "_KEY",
    "_TOKEN",
    "_PASSWORD",
    "_USER_AGENT",
)


def _is_protected_key(key: str) -> bool:
    return key.endswith(PROTECTED_ENV_SUFFIXES)


def _is_env_lookup_call(node: ast.Call) -> bool:
    """Match `os.getenv(...)` and `os.environ.get(...)` calls strictly."""
    if not isinstance(node.func, ast.Attribute):
        return False
    if node.func.attr == "getenv" and isinstance(node.func.value, ast.Name) and node.func.value.id == "os":
        return True
    if (
        node.func.attr == "get"
        and isinstance(node.func.value, ast.Attribute)
        and node.func.value.attr == "environ"
        and isinstance(node.func.value.value, ast.Name)
        and node.func.value.value.id == "os"
    ):
        return True
    return False


def test_no_hardcoded_protected_env_defaults_in_python_source() -> None:
    """Block ALL non-empty literal fallback defaults on os.getenv / os.environ.get across all packages."""
    violations: List[str] = []
    for pkg in PACKAGE_ROOTS:
        pkg_dir = PROJECT_ROOT / pkg
        if not pkg_dir.exists():
            continue
        for py_path in sorted(pkg_dir.rglob("*.py")):
            tree = ast.parse(py_path.read_text(encoding="utf-8"), filename=str(py_path))
            for node in ast.walk(tree):
                if (
                    isinstance(node, ast.Call)
                    and _is_env_lookup_call(node)
                    and node.args
                    and isinstance(node.args[0], ast.Constant)
                    and isinstance(node.args[0].value, str)
                ):
                    key = node.args[0].value
                    if len(node.args) >= 2:
                        default_node = node.args[1]
                        if (
                            isinstance(default_node, ast.Constant)
                            and isinstance(default_node.value, str)
                            and default_node.value.strip()
                        ):
                            rel = py_path.relative_to(PROJECT_ROOT)
                            violations.append(
                                f"{rel}:{node.lineno}: {key} has hardcoded literal fallback {default_node.value!r}"
                            )
    assert violations == [], "Env policy violations found:\n" + "\n".join(violations)


def test_no_tracked_env_example_file() -> None:
    """Ensure `.env.example` is absent so environment schema/values are not published."""
    env_example = PROJECT_ROOT / ".env.example"
    assert not env_example.exists(), ".env.example must not exist under env_policy.md"


def test_require_env_fails_fast_when_unset(monkeypatch: pytest.MonkeyPatch) -> None:
    """Lazy fail-fast helper must raise RerankerUnavailableError when key is missing."""
    from embedding.reranker import RerankerUnavailableError, require_env

    monkeypatch.delenv("RERANKER_MODEL", raising=False)
    with pytest.raises(RerankerUnavailableError, match="RERANKER_MODEL"):
        require_env("RERANKER_MODEL")
