# SPDX-License-Identifier: Apache-2.0
"""Citation scoring of scripts/benchmark, checked against the backend's real SSE frames."""

from __future__ import annotations

import importlib
import importlib.util
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from app.routes import chat as chat_routes

BENCHMARK_DIR = Path(__file__).resolve().parents[2] / "scripts" / "benchmark"
GOLD = "docs/context/CONTEXT-002.md"


def _load(module: str) -> Any:
    """Load under an alias: `scripts` already resolves to backend/scripts in this suite."""
    alias = "rag_benchmark"
    if alias not in sys.modules:
        spec = importlib.util.spec_from_file_location(
            alias, BENCHMARK_DIR / "__init__.py", submodule_search_locations=[str(BENCHMARK_DIR)]
        )
        assert spec and spec.loader
        package = importlib.util.module_from_spec(spec)
        sys.modules[alias] = package
        spec.loader.exec_module(package)
    return importlib.import_module(f"{alias}.{module}")


metrics = _load("metrics")
run_benchmark = _load("run_benchmark")


@pytest.mark.parametrize(
    "title",
    [
        GOLD,
        "CONTEXT-002.md",
        "CONTEXT-002",  # the runner uploads with displayName = file stem
        "context-002.MD",
    ],
)
def test_citation_hit_ignores_positional_source_id(title: str):
    assert metrics.citation_hit([{"sourceId": "cit-0", "title": title}], [GOLD]) == 1


@pytest.mark.parametrize(
    "title",
    [
        "CONTEXT-003.md",
        "CONTEXT-002.pdf",
        "other/CONTEXT-002.md",
        "CONTEXT",
        None,
    ],
)
def test_citation_hit_rejects_other_documents(title: str | None):
    assert metrics.citation_hit([{"sourceId": "cit-0", "title": title}], [GOLD]) == 0


def test_citation_hit_checks_every_citation_and_field():
    citations = [
        {"sourceId": "cit-0", "title": "unrelated"},
        {"sourceId": "cit-1", "title": "Quarterly report", "uri": GOLD},
    ]
    assert metrics.citation_hit(citations, [GOLD]) == 1


def test_citation_hit_keeps_dots_in_document_names():
    assert metrics.citation_hit([{"title": "report.v2"}], ["report.v2.pdf"]) == 1
    assert metrics.citation_hit([{"title": "report"}], ["report.v2.pdf"]) == 0


def test_citation_hit_without_gold_or_citations():
    assert metrics.citation_hit([{"title": GOLD}], []) is None
    assert metrics.citation_hit([], [GOLD]) == 0


def test_client_scores_citation_from_backend_stream():
    rag = SimpleNamespace(
        extract_citations_from_response=lambda _resp: [
            {"index": 0, "title": "CONTEXT-002", "uri": None, "snippet": "excerpt"}
        ]
    )
    body = "".join(
        [
            ": keepalive 1\n\n",
            'data: {"type": "text-delta", "id": "t", "delta": "It streams answers."}\n\n',
            *chat_routes._citation_frames(rag, object()),
            chat_routes._finish_frame(prompt_tokens=1, completion_tokens=1, model="gemini-2.5-flash"),
            "data: [DONE]\n\n",
        ]
    )
    client = run_benchmark.ApiClient("http://test/api", token="test")
    client.session = httpx.Client(transport=httpx.MockTransport(lambda _request: httpx.Response(200, text=body)))

    answer, citations, _latency, status = client.ask(1, "q", timeout=5, model=None, top_k=5, language=None)

    assert status == "ok"
    assert answer == "It streams answers."
    assert metrics.citation_hit(citations, [GOLD]) == 1
