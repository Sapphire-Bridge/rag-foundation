from __future__ import annotations

import json
from decimal import Decimal
from types import SimpleNamespace

import pytest

from app.models import ChatHistory, ChatSession, Document, QueryLog, Store, User
from app.routes import chat as chat_routes
from tests.fixtures.benchmark import source_frames


def _payload(frame: str) -> dict:
    assert frame.startswith("data: ")
    return json.loads(frame.removeprefix("data: ").strip())


def test_mark_error_records_state_and_retry_hint():
    state = chat_routes._StreamState(last_send=0)

    frame = chat_routes._mark_error(
        state,
        "stream_backpressure",
        "Client too slow to receive stream. Please retry.",
        503,
        retry_after_ms=250,
    )

    payload = _payload(frame)
    assert state.error_sent is True
    assert state.last_error_code == "stream_backpressure"
    assert state.last_error_message == "Client too slow to receive stream. Please retry."
    assert payload["type"] == "error"
    assert payload["code"] == "stream_backpressure"
    assert payload["status"] == 503
    assert payload["retryAfterMs"] == 250


def test_citation_frames_preserve_source_document_wire_format():
    rag = SimpleNamespace(
        extract_citations_from_response=lambda _resp: [
            {
                "index": 3,
                "title": "Source title",
                "uri": "mock://source",
                "snippet": "Relevant excerpt",
            }
        ]
    )

    frames = list(chat_routes._citation_frames(rag, object()))

    assert len(frames) == 1
    payload = _payload(frames[0])
    assert payload == {
        "type": "source-document",
        "sourceId": "cit-3",
        "mediaType": "file",
        "title": "Source title",
        "snippet": "Relevant excerpt",
    }


def _citation_payload(citation: dict, stores: dict[str, int] | None = None) -> dict:
    rag = SimpleNamespace(extract_citations_from_response=lambda _resp: [{"index": 0, "snippet": None, **citation}])
    return _payload(next(chat_routes._citation_frames(rag, object(), stores)))


@pytest.mark.parametrize(
    ("uri", "expected"),
    [
        ("%2Fhome%2Fdemo%2Fa.md", {"filename": "a.md"}),
        ("%252Fhome%252Fdemo%252Fa.md", {"filename": "a.md"}),
        ("%2e%2e/demo/a.md", {"filename": "a.md"}),
        ("%25252525252Fdemo", {}),
        ("foo/a.md?tag=DEMO#x", {}),
        ("foo/a.md%3Ftag=DEMO", {}),
        ("foo/a.md;tag=DEMO", {}),
        ("a.md\nsecret", {}),
        ("gs://bucket-demo", {}),
        ("gs://bucket-demo/", {}),
        ("gs%3A//bucket-demo/a.md", {"filename": "a.md"}),
        ("custom://zone/a.md", {}),
        ("custom:zone/a.md", {}),
        ("file:/demo/a.md", {"filename": "a.md"}),
        ("file:///demo/a.md", {"filename": "a.md"}),
        ("\\\\server\\share\\dir\\a.md", {"filename": "a.md"}),
        ("\\\\server\\share", {}),
        ("~/private/a.md", {"filename": "a.md"}),
        ("https://user:pw@host/a.md#frag", {"filename": "a.md"}),
        ("https://host/v1/fileSearchStores/other-tenant", {}),
        ("beta/policy.md", {"uri": "beta/policy.md", "filename": "policy.md"}),
        ("beta\\policy.md", {"uri": "beta/policy.md", "filename": "policy.md"}),
        ("files/policy.md", {"uri": "files/policy.md", "filename": "policy.md"}),
        ("/srv/app/tmp/policy.md", {"filename": "policy.md"}),
        ("C:\\internal\\policy.md", {"filename": "policy.md"}),
        ("../secret/policy.md", {"filename": "policy.md"}),
        ("gs://private-bucket/tenant-7/policy.pdf", {"filename": "policy.pdf"}),
        ("https://host/internal/policy.pdf?token=abc", {"filename": "policy.pdf"}),
        ("fileSearchStores/other-tenant/documents/abc", {}),
        ("files/abc123", {}),
        ("mock://document", {}),
        ("", {}),
        (None, {}),
    ],
)
def test_citation_frame_adds_only_safe_source_reference(uri, expected):
    payload = _citation_payload({"title": "policy", "uri": uri})

    assert {key: payload[key] for key in ("uri", "filename") if key in payload} == expected
    assert (payload["sourceId"], payload["title"]) == ("cit-0", "policy")


@pytest.mark.parametrize(
    ("citation", "stores", "expected"),
    [
        ({"store": "fileSearchStores/b"}, {"fileSearchStores/a": 1, "fileSearchStores/b": 2}, {"storeId": 2}),
        ({"store": None}, {"fileSearchStores/a": 1}, {}),  # not named by the provider, so not claimed
        ({"store": None}, {"fileSearchStores/a": 1, "fileSearchStores/b": 2}, {}),
        ({"store": None, "source_type": "web", "uri": "https://host/policy.md"}, {"fileSearchStores/a": 1}, {}),
    ],
)
def test_citation_frame_names_only_queried_stores(citation, stores, expected):
    payload = _citation_payload({"title": "policy", **citation}, stores)

    assert {key: payload[key] for key in ("storeId", "filename") if key in payload} == expected
    assert "foreign" not in json.dumps(payload)


@pytest.mark.parametrize("stores", [{"fileSearchStores/a": 1}, {}])
def test_source_from_another_store_is_left_out(stores):
    citations = [
        {"index": 0, "title": "secret", "uri": "other/foreign.md", "snippet": "secret", "store": "fileSearchStores/x"},
        {"index": 1, "title": "policy", "uri": "policy.md", "snippet": "own", "store": "fileSearchStores/a"},
    ]
    rag = SimpleNamespace(extract_citations_from_response=lambda _resp: citations)

    frames = list(chat_routes._citation_frames(rag, object(), stores))

    assert [_payload(f)["sourceId"] for f in frames] == (["cit-1"] if stores else [])
    assert "secret" not in "".join(frames)


OWN_AND_OTHER_STORE = "https://svc.invalid/v1beta/fileSearchStores/{}/documents/2"


@pytest.mark.parametrize(
    "query", ["", "?alt=media", "?label=%23note", "?label=%3F", "?q=100%25", "?a=%2523&b=%253F", "#%23", "?x=%00"]
)
def test_uri_of_another_store_is_noticed_whatever_its_query_holds(query):
    def frames(store: str) -> str:
        source = {"title": "memo.md", "store": "fileSearchStores/a", "uri": OWN_AND_OTHER_STORE.format(store) + query}
        return source_frames(source, stores={"fileSearchStores/a": 1}, names={"memo.md"})

    assert frames("b") == ""
    own = _payload(frames("a"))
    assert (own["title"], own["storeId"]) == ("memo.md", 1)
    assert not {"uri", "filename"} & set(own)
    assert "svc.invalid" not in json.dumps(own) and "label" not in json.dumps(own)


@pytest.mark.parametrize(
    ("title", "uri", "expected"),
    [
        (None, "gs://bucket-demo/a.md?tag=DEMO", "a.md"),
        (None, "docs/a.md", "a.md"),
        (None, "gs://bucket-demo", "Source"),
        ("", None, "Source"),
        ("gs://bucket-demo/dir/a.md?tag=DEMO", None, "a.md"),
        ("See gs://bucket-demo/dir", None, "Source"),
        ("Read error in /srv/bucket-demo/a.md", None, "Source"),
        ("/home/demo/a.md", None, "a.md"),
        ("%2Fhome%2Fdemo%2Fa.md", None, "a.md"),
        ("C:\\internal\\a.md", None, "a.md"),
        ("custom:zone/a.md", None, "Source"),
        ("foo/a.md?tag=DEMO", None, "Source"),
        ("fileSearchStores/x/documents/y", None, "Source"),
        # Inside other text, whatever stands before it.
        ("Note (/srv/bucket-demo/a.md)", "docs/b.md", "b.md"),
        ("Note:/srv/bucket-demo/a.md", "docs/b.md", "b.md"),
        ("[Note]/srv/bucket-demo/a.md", "docs/b.md", "b.md"),
        ("Note (C:\\bucket-demo\\a.md)", "docs/b.md", "b.md"),
        ("Note (\\\\bucket-demo\\a.md)", "docs/b.md", "b.md"),
        ("Note (~demo/bucket-demo/a.md)", "docs/b.md", "b.md"),
        ("Note ../bucket-demo/a.md", "docs/b.md", "b.md"),
        ("Note%20%28%2Fsrv%2Fbucket-demo%2Fa.md%29", "docs/b.md", "b.md"),
        ("Report v2.pdf?token=DEMO", "docs/b.md", "b.md"),
        ("Report v2.pdf#sig=DEMO", "docs/b.md", "b.md"),
        ("Note (/bucket-demo)", "docs/b.md", "b.md"),
        ("Note [C:/bucket-demo]", "docs/b.md", "b.md"),
        ("Report v2.pdf?DEMO", "docs/b.md", "b.md"),
        ("Report v2.pdf ?token=DEMO", "docs/b.md", "b.md"),
        ("Report v2.pdf;token=DEMO", "docs/b.md", "b.md"),
        # Ordinary titles stay as they are.
        ("Section A.B", "docs/b.md", "Section A.B"),
        ("Report (2026/27), TCP/IP and C++/CLI", None, "Report (2026/27), TCP/IP and C++/CLI"),
        ("Prices in \u20ac/kg (approx.)", None, "Prices in \u20ac/kg (approx.)"),
        ("Why C#? a=b", None, "Why C#? a=b"),
        ("Quarterly report", "gs://bucket-demo/x.pdf", "Quarterly report"),
        ("alpha/policy.md", None, "alpha/policy.md"),
        ("Q&A: how much? 100%", None, "Q&A: how much? 100%"),
        ("Pros/cons: which one?", None, "Pros/cons: which one?"),
    ],
)
def test_citation_title_follows_the_same_rule_as_the_other_fields(title, uri, expected):
    payload = _citation_payload({"title": title, "uri": uri})

    assert payload["title"] == expected
    assert "bucket-demo" not in json.dumps(payload) and "DEMO" not in json.dumps(payload)


def test_web_source_is_marked_and_names_no_document():
    payload = _citation_payload(
        {"title": "policy.md", "uri": "https://host/policy.md?token=abc", "source_type": "web"},
        {"fileSearchStores/a": 1},
    )

    assert payload["sourceType"] == "web"
    assert not {"uri", "filename", "storeId"} & set(payload)
    assert "token" not in json.dumps(payload)


@pytest.mark.parametrize(
    ("uri", "names", "expected"),
    [
        ("gs://bucket/beta/policy.md", {"alpha/policy.md", "beta/policy.md"}, "beta/policy.md"),
        ("gs://bucket/7/12/policy.md", {"alpha/policy.md", "beta/policy.md"}, None),
        ("gs://bucket/7/12/policy.md", {"policy.md"}, "policy.md"),
        ("notes: 1?.md", {"notes: 1?.md"}, "notes: 1?.md"),
    ],
)
def test_known_document_name_is_recognized_in_a_provider_location(uri, names, expected):
    rag = SimpleNamespace(extract_citations_from_response=lambda _resp: [{"index": 0, "title": "t", "uri": uri}])

    payload = _payload(next(chat_routes._citation_frames(rag, object(), None, names.intersection)))

    assert payload.get("uri") == expected
    assert "bucket" not in json.dumps(payload)


@pytest.mark.parametrize(
    ("title", "uri", "shortened"),
    [
        ("t", "gs://bucket/x/beta/policy.md", ["uri"]),
        ("t", "gs://bucket/BETA/policy.md", ["uri"]),
        ("t", "custom://zone/policy.md", ["uri"]),
        ("t", "beta/policy.md?tag=x", ["uri"]),
        ("t", "gs://bucket/files/beta/policy", ["uri"]),
        ("gs://bucket/BETA/policy.md", "beta/policy.md", ["title"]),
        ("See gs://bucket/x", None, ["title"]),
        # Nothing is missing, or it says nothing about the document.
        ("t", "gs://bucket/beta/policy.md", None),
        ("t", "gs://bucket/policy.md", None),
        ("t", "beta/policy.md", None),
        ("t", "files/abc123", None),
        ("t", "https://host/v1/fileSearchStores/s/documents/d", None),
        ("t", "mock://document", None),
        ("t", None, None),
    ],
)
def test_frame_says_which_fields_lost_a_part_of_the_location(title, uri, shortened):
    citation = {"index": 0, "title": title, "uri": uri}
    rag = SimpleNamespace(extract_citations_from_response=lambda _resp: [citation])

    payload = _payload(next(chat_routes._citation_frames(rag, object(), None, {"beta/policy.md"}.intersection)))

    assert payload.get("shortened") == shortened
    assert "bucket" not in json.dumps(payload) and "BETA" not in json.dumps(payload)


def test_web_title_shows_no_location():
    payload = _citation_payload({"title": "Note (/srv/demo/a.md)", "uri": None, "source_type": "web"})
    assert payload["title"] == "Source"


def test_document_names_come_only_from_the_queried_stores(session_factory, db_session):
    for user_id in (881, 882):
        db_session.add(User(id=user_id, email=f"names-{user_id}@example.com", hashed_password="", is_active=True))
    db_session.commit()
    for store_id, user_id in ((71, 881), (72, 882)):
        db_session.add(Store(id=store_id, user_id=user_id, display_name="S", fs_name=f"fileSearchStores/{store_id}"))
    db_session.commit()
    gone = Document(store_id=71, filename="g.md", display_name="gone.md", size_bytes=1)
    db_session.add_all(
        [
            Document(store_id=71, filename="p.md", display_name="own.md", size_bytes=1),
            Document(store_id=72, filename="p.md", display_name="foreign.md", size_bytes=1),
            gone,
        ]
    )
    gone.soft_delete()
    db_session.commit()

    names = chat_routes._display_names(session_factory, [71], {"own.md", "foreign.md", "gone.md", "other.md"})

    assert names == {"own.md"}


@pytest.mark.parametrize(
    "uri",
    [
        " fileSearchStores/b/documents/2",
        "\tfileSearchStores/b/documents/2",
        "https://svc.invalid/x#fileSearchStores/b/documents/2",
        "https://svc.invalid/x?name=fileSearchStores%2Fb%2Fdocuments%2F2",
    ],
)
def test_another_store_is_noticed_wherever_the_uri_names_it(uri):
    source = {"title": "memo.md", "store": "fileSearchStores/a", "uri": uri}

    assert source_frames(source, stores={"fileSearchStores/a": 1}, names={"memo.md"}) == ""
    own = {**source, "uri": uri.replace("Stores/b", "Stores/a").replace("Stores%2Fb", "Stores%2Fa") + " "}
    assert source_frames(own, stores={"fileSearchStores/a": 1}, names={"memo.md"}) != ""


def test_all_document_names_are_read_only_for_a_title_that_needs_them():
    def read_names() -> list[str]:
        reads.append(1)
        return ["Policies (2026)/HR/salary.md", "memo.md"]

    reads: list[int] = []
    usual = {"memo", "beta/policy.md", "gs://bucket/7/policy.md", "/srv/7/policy.md", "Section A.B", "files/abc123"}

    assert (chat_routes.similar_names(read_names, usual), reads) == (set(), [])
    assert chat_routes.similar_names(read_names, usual | {"Policies (2026)/HR/SALARY"}) == {
        "Policies (2026)/HR/salary.md"
    }


def test_finish_frame_exposes_frontend_usage_contract():
    frame = chat_routes._finish_frame(prompt_tokens=12, completion_tokens=8, model="gemini-2.5-flash")

    payload = _payload(frame)

    assert payload["type"] == "finish"
    assert payload["finishReason"] == "stop"
    assert payload["promptTokens"] == 12
    assert payload["completionTokens"] == 8
    assert payload["usage"] == {
        "prompt_tokens": 12,
        "completion_tokens": 8,
        "model": "gemini-2.5-flash",
    }


def test_resolve_final_usage_prefers_sdk_usage_metadata(monkeypatch):
    calls: list[tuple] = []
    monkeypatch.setattr(chat_routes, "log_json", lambda *args, **kwargs: calls.append((args, kwargs)))
    final_resp = SimpleNamespace(
        usage_metadata=SimpleNamespace(
            prompt_token_count="11",
            candidates_token_count="4",
        )
    )

    prompt_tokens, completion_tokens = chat_routes._resolve_final_usage(
        final_resp,
        prompt_tokens_est=7,
        completion_tokens_est=2,
        assistant_text_parts=["ignored"],
        user_id=1,
        model="gemini-2.5-flash",
    )

    assert (prompt_tokens, completion_tokens) == (11, 4)
    assert calls == []


def test_resolve_final_usage_falls_back_to_local_estimate(monkeypatch):
    calls: list[tuple] = []
    monkeypatch.setattr(chat_routes, "log_json", lambda *args, **kwargs: calls.append((args, kwargs)))

    prompt_tokens, completion_tokens = chat_routes._resolve_final_usage(
        None,
        prompt_tokens_est=7,
        completion_tokens_est=0,
        assistant_text_parts=["hello world"],
        user_id=1,
        model="gemini-2.5-flash",
    )

    assert prompt_tokens == 7
    assert completion_tokens == chat_routes._estimate_tokens_from_text("hello world")
    assert calls
    assert calls[0][0][1] == "chat_usage_metadata_missing"


def test_finalize_and_persist_records_query_and_assistant_message(session_factory, db_session):
    user = User(
        id=123,
        email="stream-helper@example.com",
        hashed_password="",
        is_active=True,
        email_verified=True,
        is_admin=False,
    )
    db_session.add(user)
    db_session.commit()

    session = ChatSession(id="helper-session", user_id=user.id, store_id=None, title="Helper test")
    db_session.add(session)
    db_session.commit()

    result = chat_routes._finalize_and_persist(
        session_factory,
        user_id=user.id,
        store_id_for_cost=None,
        store_id_for_history=None,
        session_id=session.id,
        model="gemini-2.5-flash",
        project_id=44,
        tags={"suite": "stream-helper"},
        final_resp=SimpleNamespace(usage_metadata=SimpleNamespace(prompt_token_count=12, candidates_token_count=8)),
        prompt_tokens_est=1,
        completion_tokens_est=1,
        assistant_text_parts=["assistant reply"],
    )

    db_session.expire_all()
    query_log = db_session.query(QueryLog).filter(QueryLog.user_id == user.id).one()
    message = db_session.query(ChatHistory).filter(ChatHistory.session_id == session.id).one()

    assert result.prompt_tokens == 12
    assert result.completion_tokens == 8
    assert result.cost_result.total_cost_usd > Decimal("0")
    assert result.over_budget is False
    assert query_log.project_id == 44
    assert query_log.tags == {"suite": "stream-helper"}
    assert message.role == "assistant"
    assert message.content == "assistant reply"


def test_log_failed_stream_records_partial_output_cost(session_factory, db_session):
    user = User(
        id=456,
        email="failed-stream@example.com",
        hashed_password="",
        is_active=True,
        email_verified=True,
        is_admin=False,
    )
    db_session.add(user)
    db_session.commit()

    chat_routes._log_failed_stream(
        session_factory,
        user_id=user.id,
        store_id=None,
        model="gemini-2.0-flash",
        project_id=77,
        tags={"suite": "stream-helper"},
        error_code="upstream_unavailable",
        prompt_tokens=200,
        completion_tokens=50,
    )

    db_session.expire_all()
    query_log = db_session.query(QueryLog).filter(QueryLog.user_id == user.id).one()
    expected = chat_routes.calc_query_cost("gemini-2.0-flash", 200, 50)

    assert query_log.prompt_tokens == 200
    assert query_log.completion_tokens == 50
    assert query_log.cost_usd == expected.total_cost_usd
    assert query_log.cost_usd > Decimal("0")
    assert query_log.project_id == 77
    assert query_log.tags == {"suite": "stream-helper", "error_code": "upstream_unavailable"}


def test_log_failed_stream_before_first_delta_remains_zero_cost(session_factory, db_session):
    user = User(
        id=457,
        email="failed-before-delta@example.com",
        hashed_password="",
        is_active=True,
        email_verified=True,
        is_admin=False,
    )
    db_session.add(user)
    db_session.commit()

    chat_routes._log_failed_stream(
        session_factory,
        user_id=user.id,
        store_id=None,
        model="gemini-2.0-flash",
        project_id=None,
        tags=None,
        error_code="upstream_unavailable",
        prompt_tokens=200,
        completion_tokens=0,
    )

    db_session.expire_all()
    query_log = db_session.query(QueryLog).filter(QueryLog.user_id == user.id).one()

    assert query_log.prompt_tokens == 200
    assert query_log.completion_tokens == 0
    assert query_log.cost_usd == Decimal("0")
    assert query_log.tags == {"error_code": "upstream_unavailable"}


def test_log_failed_stream_cost_log_uses_safe_structured_fields(monkeypatch):
    captured: dict[str, object] = {}

    class FailingSession:
        def add(self, _obj):
            return None

        def commit(self):
            raise RuntimeError("raw user_id=123 should not be logged")

        def rollback(self):
            captured["rolled_back"] = True

        def close(self):
            captured["closed"] = True

    def fake_error(*args, **kwargs):
        captured["args"] = args
        captured["kwargs"] = kwargs

    monkeypatch.setattr(chat_routes.logging, "error", fake_error)

    chat_routes._log_failed_stream(
        lambda: FailingSession(),
        user_id=123,
        store_id=None,
        model="gemini-2.0-flash",
        project_id=None,
        tags=None,
        error_code="upstream_unavailable",
        prompt_tokens=200,
        completion_tokens=50,
    )

    assert captured["rolled_back"] is True
    assert captured["closed"] is True
    assert captured["args"] == ("Failed to log failed stream cost",)
    kwargs = captured["kwargs"]
    assert "exc_info" not in kwargs
    assert kwargs["extra"] == {
        "user_id": "[REDACTED]",
        "failure_site": "failed_stream_cost",
    }
    assert "123" not in str(kwargs["extra"])


def test_finalize_and_persist_cost_log_uses_safe_structured_fields(monkeypatch):
    captured: dict[str, object] = {}

    class FailingSession:
        def add(self, _obj):
            return None

        def commit(self):
            raise RuntimeError("commit failed")

        def rollback(self):
            captured["rolled_back"] = True

        def close(self):
            captured["closed"] = True

    def fake_error(*args, **kwargs):
        captured["args"] = args
        captured["kwargs"] = kwargs

    monkeypatch.setattr(chat_routes.logging, "error", fake_error)

    chat_routes._finalize_and_persist(
        lambda: FailingSession(),
        user_id=123,
        store_id_for_cost=None,
        store_id_for_history=None,
        session_id="helper-session",
        model="gemini-2.5-flash",
        project_id=None,
        tags=None,
        final_resp=SimpleNamespace(usage_metadata=SimpleNamespace(prompt_token_count=0, candidates_token_count=0)),
        prompt_tokens_est=0,
        completion_tokens_est=0,
        assistant_text_parts=[],
    )

    assert captured["rolled_back"] is True
    assert captured["closed"] is True
    assert captured["args"] == ("Failed to log query cost",)
    kwargs = captured["kwargs"]
    assert "exc_info" not in kwargs
    assert kwargs["extra"] == {
        "user_id": "[REDACTED]",
        "failure_site": "query_cost",
    }
    assert "123" not in str(kwargs["extra"])
