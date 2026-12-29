# SPDX-License-Identifier: Apache-2.0
"""
An upload without an answer, from the provider's SDK to the result of a benchmark run.

Only the SDK is simulated. The worker, GeminiRag, the document API and the runner are real,
because each of them has already hidden such an upload from the next one.
"""

from __future__ import annotations

import hashlib
import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable, cast

import httpx
import pytest

from app.config import settings
from app.genai import errors
from app.models import Document, DocumentStatus, Store, User
from app.services import ingestion
from app.services.gemini_rag import GeminiRag
from tests.fixtures.benchmark import Bench, answer, api_client, load

runner = load("run_benchmark")
STORE: dict[str, Any] = {"id": 41, "display_name": "bench", "fs_name": "fileSearchStores/a"}


class _Sdk:
    """Answers the n-th upload with the n-th outcome, and every later one with the last."""

    def __init__(self, outcomes: list[Any], operation_error: str | None) -> None:
        self.outcomes, self.operation_error = outcomes, operation_error
        self.uploads = 0
        self.file_search_stores = self.operations = self

    def upload_to_file_search_store(self, **_kwargs: Any) -> Any:
        outcome = self.outcomes[min(self.uploads, len(self.outcomes) - 1)]
        self.uploads += 1
        if outcome == "timeout":
            raise httpx.ReadTimeout("no answer")
        if isinstance(outcome, int):
            error = (errors.ServerError if outcome >= 500 else errors.APIError)(f"HTTP {outcome}")
            error.code = outcome
            raise error
        return SimpleNamespace(name="operations/1", file=SimpleNamespace(name="files/1"))

    def get(self, _operation: Any) -> dict[str, Any]:
        return {"done": True, "error": self.operation_error}


class _Run:
    def __init__(self, client: Any, headers: dict[str, str], session_factory: Any, root: Path) -> None:
        self.api, self.headers, self.session_factory = client, headers, session_factory
        self.bench = Bench(root, [{"id": "q1", "question": "How long?", "answer": "14"}], {"a.md": "14 days"})
        self.staged = root / "staged"
        self.chats = 0
        self.during: Callable[[], Any] = lambda: None

    def ingest(self, name: str, content: bytes, sdk: _Sdk, monkeypatch: pytest.MonkeyPatch) -> None:
        with self.session_factory() as db:
            document = Document(
                store_id=STORE["id"],
                filename=name,
                display_name=name,
                size_bytes=len(content),
                content_sha256=hashlib.sha256(content).hexdigest(),
            )
            db.add(document)
            db.commit()
            document_id = int(cast(Any, document).id)
        self.staged.write_bytes(content)
        rag = GeminiRag(api_key=None)
        rag.client = sdk
        monkeypatch.setattr(ingestion, "get_rag_client", lambda: rag)
        ingestion.run_ingestion_sync(STORE["id"], document_id, str(self.staged), self.session_factory)

    def documents(self) -> dict[str, dict[str, Any]]:
        response = self.api.get(f"/api/documents/store/{STORE['id']}", headers=self.headers)
        assert response.status_code == 200
        return {d["display_name"]: d for d in response.json()}

    def handle(self, request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/chat":
            self.chats += 1
            with ThreadPoolExecutor(1) as other_thread:
                other_thread.submit(self.during).result()
            return httpx.Response(200, text=answer("14"))
        assert request.method == "GET"
        return httpx.Response(200, json=self.api.get(request.url.path, headers=self.headers).json())

    def start(self) -> dict[str, Any]:
        path = self.bench.root / "questions.jsonl"
        path.write_text("".join(json.dumps(q) + "\n" for q in self.bench.questions))
        config = {"display_name": "bench", "questions": str(path), "docs_path": str(self.bench.docs)}
        definition = runner.BenchmarkDef.from_dict("test", config)
        return runner.run_benchmark(api_client(self.handle), definition, self.bench.out, force_skip_upload=True)


@pytest.fixture
def run(client, db_session, session_factory, auth_headers, make_token, tmp_path, monkeypatch) -> _Run:
    """A store that holds exactly the expected file."""
    monkeypatch.setattr("tenacity.nap.time", SimpleNamespace(sleep=lambda _seconds: None))
    db_session.add(User(id=41, email="uploads@example.com", hashed_password="", is_active=True, email_verified=True))
    db_session.commit()
    db_session.add(Store(user_id=41, **STORE))
    db_session.commit()
    run = _Run(client, auth_headers(make_token(41)), session_factory, tmp_path)
    run.ingest("a.md", b"14 days", _Sdk(["ok"], None), monkeypatch)
    return run


def _stored(session_factory: Any, name: str) -> tuple[DocumentStatus, bool]:
    with session_factory() as db:
        document = db.query(Document).filter_by(store_id=STORE["id"], display_name=name).one()
        return document.status, document.indexing_unsettled


@pytest.mark.parametrize("moment", ["before_start", "during_questions"])
@pytest.mark.parametrize("first", ["timeout", 503])
@pytest.mark.parametrize(
    ("then", "operation_error"), [(400, None), ("ok", "unsupported file")], ids=["rejected", "operation-failed"]
)
def test_an_attempt_without_an_answer_is_never_forgotten(
    run, session_factory, monkeypatch, moment, first, then, operation_error
):
    def add_document() -> None:
        run.ingest("extra.md", b"99 days", _Sdk([first, then], operation_error), monkeypatch)

    if moment == "before_start":
        add_document()
    else:
        run.during = add_document

    summary = run.start()

    assert _stored(session_factory, "extra.md") == (DocumentStatus.ERROR, True)
    extra = run.documents()["extra.md"]
    assert (extra["status"], extra["indexing_unsettled"]) == ("ERROR", True)
    assert (summary["status"], summary["valid"], runner.exit_code(summary)) == ("invalid", False, 2)
    assert [e["code"] for e in summary["errors"]] == ["unsettled_document"]
    assert not {"em", "f1", "citation_hit_rate", "refusal_rate"} & set(summary)
    if moment == "before_start":
        assert (run.chats, run.bench.rows()) == (0, []) and "diagnostics" not in summary
    else:
        assert (run.chats, summary["diagnostics"]["count"]) == (1, 1)


@pytest.mark.parametrize(
    ("outcomes", "operation_error", "unsettled"),
    [
        pytest.param([400], None, False, id="always-rejected"),
        pytest.param([429, 400], None, False, id="rate-limit-then-rejected"),
        pytest.param(["ok"], "unsupported file", False, id="operation-failed"),
        pytest.param([503], None, True, id="always-503"),
    ],
)
def test_only_a_certain_failure_leaves_the_run_valid(
    run, session_factory, monkeypatch, outcomes, operation_error, unsettled
):
    run.ingest("extra.md", b"99 days", _Sdk(outcomes, operation_error), monkeypatch)

    assert _stored(session_factory, "extra.md") == (DocumentStatus.ERROR, unsettled)
    assert (run.start()["valid"], run.chats) == ((False, 0) if unsettled else (True, 1))


def test_clean_store_and_a_repeated_upload_of_the_expected_bytes_are_valid(run, session_factory, monkeypatch):
    assert run.start()["valid"] is True

    (run.bench.docs / "extra.md").write_bytes(b"99 days")
    run.ingest("extra.md", b"99 days", _Sdk(["timeout", "ok"], None), monkeypatch)

    assert _stored(session_factory, "extra.md") == (DocumentStatus.DONE, False)
    assert run.start()["valid"] is True


@pytest.mark.parametrize("outcome", ["timeout", 429, 503])
def test_only_the_worker_repeats_an_upload(run, monkeypatch, outcome):
    """With a second level of retries below it, the worker sees only the last of several attempts."""
    sdk = _Sdk([outcome], None)

    run.ingest("extra.md", b"99 days", sdk, monkeypatch)

    assert sdk.uploads == settings.GEMINI_RETRY_ATTEMPTS
