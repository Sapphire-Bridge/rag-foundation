# SPDX-License-Identifier: Apache-2.0
"""What the worker records about an upload whose outcome at the provider is not certain."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, cast

import pytest

import app.routes.uploads as uploads_routes
import app.services.ingestion as ingestion
from app.auth import get_current_user
from app.config import settings
from app.genai import errors
from app.models import Document, DocumentStatus, Store, User
from app.services.gemini_rag import UploadResult
from app.worker import _reset_stuck_documents


@pytest.fixture
def document(db_session) -> Document:
    db_session.add(User(id=931, email="outcome@example.com", hashed_password="", is_active=True))
    db_session.commit()
    db_session.add(Store(id=931, user_id=931, display_name="S", fs_name="fileSearchStores/931"))
    db_session.commit()
    row = Document(id=931, store_id=931, filename="a.md", display_name="a.md", size_bytes=1)
    db_session.add(row)
    db_session.commit()
    return row


@pytest.fixture
def ingest(document, db_session, session_factory, tmp_path, monkeypatch):
    """Run the worker job against a provider that behaves as told and return the document."""

    def run(status: Any = None, upload: Any = None, timeout_s: float = 60) -> Document:
        def upload_file(*_args: Any, **_kwargs: Any) -> UploadResult:
            outcome = upload.pop(0) if isinstance(upload, list) else upload
            if isinstance(outcome, BaseException):
                raise outcome
            return UploadResult(operation_name="operations/1", file_id="files/1")

        rag = SimpleNamespace(
            upload_file=upload_file, op_status=lambda _name: status, delete_document_from_store=lambda *_a, **_k: None
        )
        monkeypatch.setattr(ingestion, "get_rag_client", lambda: rag)
        monkeypatch.setattr(cast(Any, ingestion._upload_file_with_retry).retry, "sleep", lambda _s: None)
        monkeypatch.setattr(settings, "GEMINI_INGESTION_TIMEOUT_S", timeout_s)
        path = tmp_path / "staged"
        path.write_bytes(b"x")
        ingestion.run_ingestion_sync(931, 931, str(path), session_factory)
        db_session.expire_all()
        return document

    return run


FAILED = {"done": True, "error": "unsupported file"}
DONE = {"done": True, "error": None}


def _api_error(code: int) -> Exception:
    error = errors.APIError.__new__(errors.APIError)
    Exception.__init__(error, "provider error")
    error.code = code
    return error


@pytest.mark.parametrize(
    ("provider", "status", "unsettled"),
    [
        pytest.param({"status": DONE}, DocumentStatus.DONE, False, id="indexed"),
        pytest.param({"status": FAILED}, DocumentStatus.ERROR, False, id="provider-reports-failure"),
        pytest.param({"status": {"done": False}, "timeout_s": -1}, DocumentStatus.ERROR, True, id="no-answer-in-time"),
        pytest.param({"upload": _api_error(400)}, DocumentStatus.ERROR, False, id="upload-rejected"),
        pytest.param({"upload": _api_error(503)}, DocumentStatus.ERROR, True, id="upload-lost"),
        pytest.param({"upload": _api_error(408)}, DocumentStatus.ERROR, True, id="request-timeout"),
        pytest.param({"upload": TimeoutError()}, DocumentStatus.ERROR, True, id="connection-lost"),
    ],
)
def test_only_a_certain_outcome_is_settled(ingest, provider, status, unsettled):
    document = ingest(**provider)

    assert (document.status, document.indexing_unsettled) == (status, unsettled)


def test_settled_second_attempt_does_not_settle_the_first(ingest, db_session):
    """After a timeout the first upload may still get indexed, whatever happens to the next one."""
    document = ingest(status={"done": False}, timeout_s=-1)
    document.op_name = None
    db_session.commit()

    assert ingest(status=FAILED).indexing_unsettled is True
    document.op_name = None
    db_session.commit()
    assert ingest(status=DONE).indexing_unsettled is False


@pytest.mark.parametrize(
    ("second", "status", "outcome", "unsettled"),
    [
        pytest.param(_api_error(400), None, DocumentStatus.ERROR, True, id="rejected"),
        pytest.param(None, FAILED, DocumentStatus.ERROR, True, id="operation-failed"),
        pytest.param(None, DONE, DocumentStatus.DONE, False, id="indexed"),
    ],
)
def test_repeated_upload_does_not_settle_a_lost_one(ingest, second, status, outcome, unsettled):
    """The worker repeats an upload within one job. The provider may have accepted the one without an answer."""
    document = ingest(status=status, upload=[TimeoutError(), second, second])

    assert (document.status, document.indexing_unsettled) == (outcome, unsettled)


def test_worker_that_dies_leaves_an_unsettled_document(ingest, document, db_session, session_factory, monkeypatch):
    """Also after the watchdog has reset it, which removes the name of the operation."""
    with pytest.raises(SystemExit):
        ingest(upload=SystemExit())
    db_session.expire_all()
    assert (document.status, document.indexing_unsettled) == (DocumentStatus.RUNNING, True)

    monkeypatch.setattr(settings, "WATCHDOG_TTL_MINUTES", -1)
    _reset_stuck_documents(session_factory=session_factory)
    db_session.expire_all()
    assert (document.status, document.indexing_unsettled) == (DocumentStatus.ERROR, True)


def test_document_list_says_whether_the_outcome_is_certain(client, document, db_session, monkeypatch):
    client.app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(id=931)
    try:
        assert client.get("/api/documents/store/931").json()[0]["indexing_unsettled"] is False
        document.indexing_unsettled = True
        document.op_name = "operations/1"
        document.set_status(DocumentStatus.RUNNING)
        db_session.commit()
        assert client.get("/api/documents/store/931").json()[0]["indexing_unsettled"] is True

        rag = SimpleNamespace(op_status=lambda _name: DONE)
        monkeypatch.setattr(uploads_routes, "get_rag_client", lambda: rag)
        assert client.get("/api/upload/op-status/doc-931").json()["status"] == "DONE"
        assert client.get("/api/documents/store/931").json()[0]["indexing_unsettled"] is False

        # The worker did not see the end in time and gives up: the document is in the index.
        db_session.expire_all()
        document.set_status(DocumentStatus.ERROR)
        db_session.commit()
        assert client.get("/api/documents/store/931").json()[0]["indexing_unsettled"] is True
    finally:
        client.app.dependency_overrides.pop(get_current_user, None)
