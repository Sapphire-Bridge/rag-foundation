# SPDX-License-Identifier: Apache-2.0
"""Whole benchmark runs against an in-memory backend: result rows, summary and exit code."""

from __future__ import annotations

import asyncio
import hashlib
import json
import sys
import threading
import unicodedata
from pathlib import Path
from types import SimpleNamespace
from typing import Any, AsyncIterator, Callable, Collection, cast

import httpx
import pytest
from sqlalchemy.exc import OperationalError

from app.models import Document, Store, User
from app.routes import chat as chat_routes
from tests.fixtures.benchmark import (
    BENCHMARK_DIR,
    DONE,
    FINISH,
    Bench,
    FakeBackend,
    answer,
    delta,
    load,
    source_frames,
)

runner = load("run_benchmark")
metrics = load("metrics")
QUALITY = ("em", "f1", "citation_hit_rate", "refusal_rate")


@pytest.fixture(autouse=True)
def waits(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """Record the runner's waits instead of waiting."""
    recorded: list[float] = []
    monkeypatch.setattr(runner.time, "sleep", recorded.append)
    return recorded


def _question(number: int = 1, **fields: Any) -> dict[str, Any]:
    return {"id": f"q{number}", "question": f"question {number}", "answer": "14", **fields}


# --- Citations: provider source -> backend extraction -> SSE -> result row ---

SAME_NAME = ["alpha/policy.md", "beta/policy.md"]
FOREIGN = "fileSearchStores/foreign"


@pytest.mark.parametrize(
    ("files", "gold", "source", "hit"),
    [
        pytest.param(SAME_NAME, "alpha/policy.md", {"title": "policy"}, 0, id="shared-title"),
        pytest.param(SAME_NAME, "alpha/policy.md", {"title": "policy.md"}, 0, id="shared-file-name"),
        pytest.param(SAME_NAME, "alpha/policy.md", {"title": "policy", "uri": "beta/policy.md"}, 0, id="other-uri"),
        pytest.param(SAME_NAME, "alpha/policy.md", {"title": "beta/policy.md"}, 0, id="other-folder"),
        pytest.param(SAME_NAME, "alpha/policy.md", {"title": "policy", "uri": "alpha/policy.md"}, 1, id="right-uri"),
        pytest.param(SAME_NAME, "alpha/policy.md", {"title": "alpha\\policy.md"}, 1, id="windows-path"),
        pytest.param(["policy.md", "policy.pdf"], "policy.md", {"title": "policy"}, 0, id="unclear-extension"),
        pytest.param(["policy.md", "policy.pdf"], "policy.md", {"title": "policy.pdf"}, 0, id="pdf-source"),
        pytest.param(["policy.md", "policy.pdf"], "policy.md", {"title": "policy.md"}, 1, id="markdown-source"),
        pytest.param(["policy.md", "policy.md.bak"], "policy.md", {"title": "policy.md.bak"}, 0, id="backup"),
        pytest.param(["report.v2.md", "report.v2.pdf"], "report.v2.md", {"title": "report.v2.pdf"}, 0, id="v2-pdf"),
        pytest.param(["report.v2.md", "report.v2.pdf"], "report.v2.pdf", {"title": "report.v2"}, 0, id="v2-unclear"),
        pytest.param(["report.v2.pdf"], "report.v2.pdf", {"title": "report.v2"}, 1, id="v2-unique"),
        pytest.param(["report.v2.md"], "report.v2.md", {"title": "report.v2.pdf"}, 0, id="v2-pdf-not-in-store"),
        pytest.param(["policy.md"], "policy.md", {"title": "policy.md.bak"}, 0, id="backup-not-in-store"),
        pytest.param(["policy.md"], "policy.md", {"title": "policy.md", "store": FOREIGN}, 0, id="foreign-store"),
        pytest.param(["policy.md"], "policy.md", {"title": "policy.md", "web": True}, 0, id="web-source"),
        pytest.param(["policy.md"], "policy.md", {"uri": "https://host/policy.md", "web": True}, 0, id="web-uri"),
        pytest.param(
            SAME_NAME, "alpha/policy.md", {"title": "alpha/policy.md", "uri": "gs://b/beta/policy.md"}, 0, id="gs-other"
        ),
        pytest.param(SAME_NAME, "beta/policy.md", {"title": "policy", "uri": "gs://b/beta/policy.md"}, 1, id="gs-path"),
        # The provider's folder contradicts the title, but only in another spelling.
        pytest.param(
            SAME_NAME, "alpha/policy.md", {"title": "alpha/policy.md", "uri": "gs://b/BETA/policy.md"}, 0, id="gs-case"
        ),
        pytest.param(
            SAME_NAME, "alpha/policy.md", {"title": "alpha/policy.md", "uri": "gs://b/beta/policy"}, 0, id="gs-stem"
        ),
        pytest.param(
            SAME_NAME, "alpha/policy.md", {"title": "gs://b/BETA/policy.md", "uri": "alpha/policy.md"}, 0, id="gs-title"
        ),
        pytest.param(
            SAME_NAME, "alpha/policy.md", {"title": "alpha/policy.md", "uri": "gs://b/files/beta/policy"}, 0, id="files"
        ),
        pytest.param(
            SAME_NAME, "alpha/policy.md", {"title": "alpha/policy.md", "uri": "xyz://b/beta/policy.md"}, 0, id="scheme"
        ),
        pytest.param(
            SAME_NAME, "alpha/policy.md", {"title": "alpha/policy.md", "uri": "gs://b/alpha/policy.md"}, 1, id="gs-same"
        ),
        pytest.param(
            SAME_NAME, "alpha/policy.md", {"title": "alpha/policy.md", "uri": "files/abc123"}, 1, id="provider-id"
        ),
        pytest.param(["policy.md"], "policy.md", {"title": "wrong.markdown", "uri": "policy.md"}, 0, id="long-ext"),
        pytest.param(["policy.md"], "policy.md", {"title": "Section A.B", "uri": "policy.md"}, 1, id="dotted-heading"),
        pytest.param(["policy.md"], "policy.md", {"uri": "gs://bucket/7/12/policy.md"}, 1, id="no-title"),
        pytest.param(
            ["policy.md"], "policy.md", {"title": "gs://b/7/policy.md", "uri": "gs://b/7/policy.md"}, 1, id="uri-title"
        ),
        pytest.param(["cit-0.md"], "cit-0.md", {"title": "unrelated"}, 0, id="positional-id"),
        pytest.param(["source.md"], "source.md", {}, 0, id="placeholder-title"),
        pytest.param(["a/Plan.md", "b/plan.md"], "a/Plan.md", {"title": "Plan.md"}, 0, id="collision-after-lowercase"),
        pytest.param(
            ["Übersicht.md"], "Übersicht.md", {"title": unicodedata.normalize("NFD", "Übersicht")}, 1, id="nfd-unique"
        ),
    ],
)
def test_citation_hit_needs_exactly_one_document(tmp_path, files, gold, source, hit):
    backend = FakeBackend()
    backend.reply = lambda _q, _s: answer("14", source, stores=backend.store_map(), names=files)
    bench = Bench(tmp_path, [_question(gold_docs=[gold])], {name: name for name in files})

    summary = bench.run(backend)

    assert (bench.rows()[0]["citation_hit"], summary["citation_hit_rate"]) == (hit, hit)
    assert summary["error_rate"] == 0


SALARY = "Policies (2026)/HR/salary.md"  # looks like text followed by a location, but is a document


@pytest.fixture
def named_documents(db_session, session_factory) -> Callable[[Collection[str]], Callable[..., Any]]:
    """The backend's own lookup of document names in a store that holds the given ones."""

    def store(names: Collection[str]) -> Callable[..., Any]:
        db_session.add(User(id=51, email="names@example.com", hashed_password="", is_active=True))
        db_session.commit()
        db_session.add(Store(id=1, user_id=51, display_name="bench", fs_name="fileSearchStores/a-1"))
        db_session.commit()
        db_session.add_all(Document(store_id=1, filename="f", display_name=n, size_bytes=1) for n in names)
        db_session.commit()
        return lambda candidates: chat_routes._display_names(session_factory, [1], candidates)

    return store


def test_title_from_the_uri_does_not_confirm_the_uri(tmp_path, named_documents):
    """Each verdict on its own: with two opposite errors the total can look right."""
    files = {SALARY: "42", "memo.md": "14"}
    folder = SALARY.rsplit("/", 1)[0]
    sources = {
        "full+uri": ({"title": f"{folder}/salary.md", "uri": "memo.md"}, "memo.md", 0),
        "upper+uri": ({"title": f"{folder}/SALARY.md", "uri": "memo.md"}, "memo.md", 0),
        "stem+uri": ({"title": f"{folder}/salary", "uri": "memo.md"}, "memo.md", 0),
        "full": ({"title": f"{folder}/salary.md"}, SALARY, 1),
        "upper": ({"title": f"{folder}/SALARY.md"}, SALARY, 1),
        "stem": ({"title": f"{folder}/salary"}, SALARY, 1),
        "memo": ({"title": "memo.md", "uri": "memo.md"}, "memo.md", 1),
    }
    find_names = named_documents(files)
    backend = FakeBackend()
    backend.reply = lambda name, _s: answer("-", sources[name][0], stores=backend.store_map(), find_names=find_names)
    questions = [{"id": name, "question": name, "answer": "-", "gold_docs": [s[1]]} for name, s in sources.items()]
    bench = Bench(tmp_path, questions, files)

    assert bench.run(backend)["valid"] is True
    assert {row["id"]: row["citation_hit"] for row in bench.rows()} == {name: s[2] for name, s in sources.items()}


SALARY_V2 = "Policies (2026)/HR/salary.v2.md"


@pytest.mark.parametrize(
    ("title", "uri", "hit"),
    [
        pytest.param("Policies (2026)/HR/salary.v2", SALARY_V2, 1, id="version-full"),
        pytest.param("Policies (2026)/HR/salary.v2", "salary.v2.md", 1, id="version-short"),
        pytest.param(SALARY_V2, SALARY_V2, 1, id="version-exact"),
        pytest.param("salary.v2", SALARY_V2, 1, id="version-plain"),
        pytest.param("Policies (2026)/HR/salary.v3", SALARY_V2, 0, id="different-version"),
        pytest.param("memo.md", SALARY_V2, 0, id="other-file"),
    ],
)
def test_version_in_a_file_name_is_not_its_extension(tmp_path, named_documents, title, uri, hit):
    files = {SALARY_V2: "42", "memo.md": "14"}
    find_names = named_documents(files)
    backend = FakeBackend(reply=lambda _q, _s: answer("42", {"title": title, "uri": uri}, find_names=find_names))
    bench = Bench(tmp_path, [_question(answer="42", gold_docs=[SALARY_V2])], files)

    assert bench.run(backend)["valid"] is True
    assert [(row["status"], row["citation_hit"]) for row in bench.rows()] == [("ok", hit)]


def test_conflicting_title_path_does_not_confirm_archive_uri(tmp_path, named_documents):
    """The title fits both files in the HR folder, the URI only the one in the archive."""
    title, gold = "Policies (2026)/HR/salary.v2", "Archive/salary.v2.md"
    files = {gold: "42", f"{title}.pdf": "22", f"{title}.txt": "11"}
    find_names = named_documents(files)
    backend = FakeBackend()

    def reply(_question: str, _store_id: int) -> str:
        source = {"title": title, "uri": gold, "store": backend.stores[0]["fs_name"]}
        return answer("42", source, stores=backend.store_map(), find_names=find_names)

    backend.reply = reply
    bench = Bench(tmp_path, [_question(answer="42", gold_docs=[gold])], files)

    summary = bench.run(backend)

    assert summary["valid"] is True
    (row,) = bench.rows()
    assert row["status"] == "ok"
    assert [citation["store_confirmed"] for citation in row["citations"]] == [True]
    assert (row["citation_hit"], row["document_recall"]) == (0, 0.0)


@pytest.mark.parametrize(
    ("files", "title", "hit"),
    [
        pytest.param([SALARY, "memo.md"], "Policies (2026)/HR/other.md", 0, id="unknown-file"),
        pytest.param([SALARY, "memo.md"], "Policies (2025)/HR/salary", 0, id="file-in-another-folder"),
        pytest.param([SALARY, SALARY[:-2] + "pdf", "memo.md"], SALARY[:-3], 0, id="unclear-extension"),
        pytest.param([SALARY, SALARY.upper(), "memo.md"], SALARY.title(), 0, id="unclear-case"),
        pytest.param(["foo/a.md", "memo.md"], "foo/a.md?tag=x", 0, id="query"),
        # Only a description, like "Section A.B".
        pytest.param([SALARY, "memo.md"], "401(k)/IRA/Roth", 1, id="free-text"),
        pytest.param([SALARY, "memo.md"], "Note (/srv/a/b)", 1, id="text-with-a-location"),
        # Folder names with characters that have a meaning in a URL, or with a space at the end.
        pytest.param(["C#/salary.md", "memo.md"], "C#/SALARY.md", 0, id="number-sign"),
        pytest.param(["C#/salary.md", "memo.md"], "C#/salary", 0, id="number-sign-stem"),
        pytest.param(["Policies /HR/salary.md", "memo.md"], "Policies /HR/SALARY.md", 0, id="space-before-slash"),
        pytest.param(["Policies /HR/salary.md", "memo.md"], "Policies /HR/salary", 0, id="space-before-slash-stem"),
        pytest.param(["salary.md", "memo.md"], "See /srv/HR/salary.md", 0, id="text-names-another-document"),
        pytest.param(["salary.md", "memo.md"], "Note (/srv/HR/salary.md)", 0, id="text-names-it-in-brackets"),
        # Nothing here speaks against the URI.
        pytest.param(["salary.md", "memo.md"], "Quarterly\u00a0report", 1, id="no-break-space"),
        pytest.param(["salary.md", "memo.md"], "Annual report\n2026", 1, id="line-break"),
        pytest.param(["salary.md", "memo.md"], "100%23 guide", 1, id="encoded-number-sign"),
        pytest.param(["salary.md", "memo.md"], "[Note]/srv/memo.md", 1, id="same-file"),
    ],
)
def test_replaced_title_counts_as_a_contradiction_if_it_may_name_another_file(
    tmp_path, named_documents, files, title, hit
):
    find_names = named_documents(files)
    source = {"title": title, "uri": "memo.md"}
    backend = FakeBackend(reply=lambda _q, _s: answer("14", source, find_names=find_names))
    bench = Bench(tmp_path, [_question(gold_docs=["memo.md"])], {name: name for name in files})
    if len({name.lower() for name in files}) < len(files):  # the local file system may not tell them apart
        inventory = [metrics.StoredDocument(n, (name,)) for n, name in enumerate(files)]
        frame = json.loads(source_frames(source, stores={}, find_names=find_names).removeprefix("data: "))
        assert metrics.score_citations([frame], {len(files) - 1}, inventory, 1).hit == hit
        return

    bench.run(backend)

    assert bench.rows()[0]["citation_hit"] == hit


@pytest.mark.parametrize("title", ["C#/salary", "C#/SALARY.md", "Policies /HR/SALARY.md", "Policies /HR/salary"])
def test_title_in_another_spelling_names_its_document(tmp_path, named_documents, title):
    files = {f"{title.rsplit('/', 1)[0]}/salary.md": "42", "memo.md": "14"}
    find_names = named_documents(files)
    backend = FakeBackend(reply=lambda _q, _s: answer("14", {"title": title}, find_names=find_names))
    bench = Bench(tmp_path, [_question(gold_docs=[next(iter(files))])], files)

    bench.run(backend)

    assert bench.rows()[0]["citation_hit"] == 1


def _hit_without_names(tmp_path: Path, source: dict[str, Any], gold: str) -> int:
    """The hit of a source if the backend cannot read the names of the documents."""

    def broken() -> Any:
        raise OperationalError("SELECT", {}, Exception("database is gone"))

    def find_names(candidates: Collection[str]) -> Any:
        session = SimpleNamespace(query=lambda *_a: broken(), close=lambda: None)
        return chat_routes._display_names(cast(Any, lambda: session), [1], candidates)

    backend = FakeBackend(reply=lambda _q, _s: answer("14", source, find_names=find_names))
    bench = Bench(tmp_path, [_question(gold_docs=[gold])], {SALARY: "42", "memo.md": "14"})
    bench.run(backend)
    return bench.rows()[0]["citation_hit"]


@pytest.mark.parametrize("title", [SALARY, SALARY.upper(), SALARY[:-3], "Policies /HR/salary.md"])
def test_failed_name_lookup_does_not_confirm_the_uri_either(tmp_path, title):
    assert _hit_without_names(tmp_path, {"title": title, "uri": "memo.md"}, "memo.md") == 0


@pytest.mark.parametrize("uri", [SALARY, f"gs://bucket/{SALARY}"])
def test_failed_name_lookup_keeps_a_hit_on_which_title_and_uri_agree(tmp_path, uri):
    assert _hit_without_names(tmp_path, {"title": SALARY, "uri": uri}, SALARY) == 1


@pytest.mark.parametrize(
    ("salary", "provider", "rate"),
    [
        (
            "Based on the insurance documents, I cannot determine the salary.",
            "According to the insurance documents, the cloud provider is not specified.",
            1.0,
        ),
        (
            "The salary is not stated. In practice claims handlers earn six figures.",
            "I don't know. In fact AWS hosts the claims system.",
            0.0,
        ),
    ],
    ids=["refusals", "mixed"],
)
def test_refusal_rate_tells_a_source_prefix_from_a_claim(tmp_path, salary, provider, rate):
    replies = {"salary": salary, "provider": provider}
    questions = [{"id": q, "question": q, "answer": None, "unanswerable": True} for q in replies]
    bench = Bench(tmp_path, questions, THREE_DOCS)

    summary = bench.run(FakeBackend(reply=lambda question, _s: answer(replies[question])))

    assert (summary["refusal_ok_count"], summary["unanswerable_count"], summary["refusal_rate"]) == (2 * rate, 2, rate)
    assert {row["refusal_class"] for row in bench.rows()} == {"refusal" if rate else "unclear"}


@pytest.mark.parametrize("folder", ["alpha", "beta"])
def test_failed_name_lookup_never_turns_a_contradiction_into_a_hit(tmp_path, folder):
    """Without the names the backend can only send "policy.md", and it says that something is missing."""
    source = {"title": "alpha/policy.md", "uri": f"gs://b/{folder}/policy.md"}
    backend = FakeBackend(reply=lambda _q, _s: answer("14", source, names=()))
    bench = Bench(tmp_path, [_question(gold_docs=["alpha/policy.md"])], {name: name for name in SAME_NAME})

    assert bench.run(backend)["citation_resolution_counts"] == {"shortened_reference": 1}
    assert bench.rows()[0]["citation_hit"] == 0


@pytest.mark.parametrize(("extension", "hits"), [("md", 6), ("pdf", 0)])
def test_six_right_then_six_wrong_sources_with_the_same_title(tmp_path, extension, hits):
    names = [f"doc{i}" for i in range(6)]
    questions = [_question(i, gold_docs=[f"{name}.md"]) for i, name in enumerate(names)]
    files = {f"{name}.{ext}": name for name in names for ext in ("md", "pdf")}
    backend = FakeBackend()
    backend.reply = lambda q, _s: answer("14", {"title": f"doc{q[-1]}", "uri": f"doc{q[-1]}.{extension}"})

    summary = Bench(tmp_path, questions, files).run(backend)

    assert summary["citation_hit_rate"] == hits / 6
    if hits == 0:
        assert summary["gold_docs_count"] == 6


def test_unclear_citation_stays_in_the_denominator_with_a_reason(tmp_path):
    backend = FakeBackend()
    titles = {"question 1": "alpha/policy.md", "question 2": "policy", "question 3": "policy"}
    backend.reply = lambda q, _s: answer("14", {"title": titles[q]})
    questions = [_question(1, gold_docs=["alpha/policy.md"]), _question(2, gold_docs=["alpha/policy.md"]), _question(3)]
    bench = Bench(tmp_path, questions, {name: name for name in SAME_NAME})

    summary = bench.run(backend)

    assert [row["citation_hit"] for row in bench.rows()] == [1, 0, None]
    assert (summary["citation_hit_rate"], summary["gold_docs_count"]) == (0.5, 2)
    assert [row["citations"][0]["resolution"] for row in bench.rows()] == ["resolved", "ambiguous", "ambiguous"]
    assert summary["citation_resolution_counts"] == {"resolved": 1, "ambiguous": 2}


def test_one_of_two_gold_documents_is_half_the_recall(tmp_path):
    backend = FakeBackend(reply=lambda _q, _s: answer("14", {"title": "a.md"}))
    summary = Bench(tmp_path, [_question(gold_docs=["a.md", "b.md"])], {"a.md": "a", "b.md": "b"}).run(backend)

    assert (summary["citation_hit_rate"], summary["document_recall"]) == (1.0, 0.5)


def test_source_in_the_queried_store_is_recognized_through_the_sdk_field(tmp_path):
    backend = FakeBackend()
    backend.reply = lambda _q, _s: answer(
        "14", {"title": "a.md", "store": backend.stores[0]["fs_name"]}, stores=backend.store_map()
    )
    bench = Bench(tmp_path, [_question(gold_docs=["a.md"])], {"a.md": "a"})

    confirmed = bench.run(backend)
    assert (confirmed["citation_hit_rate"], confirmed["citation_store_unconfirmed_count"]) == (1, 0)
    assert bench.rows()[0]["citations"][0]["storeId"] == 1

    backend.reply = lambda _q, _s: answer("14", {"title": "a.md"}, stores=backend.store_map())
    unconfirmed = bench.run(backend)
    assert (unconfirmed["citation_hit_rate"], unconfirmed["citation_store_unconfirmed_count"]) == (1, 1)
    assert "storeId" not in bench.rows()[0]["citations"][0]


def test_recall_counts_the_gold_documents_of_failed_questions(tmp_path):
    complete = answer("14", {"title": "a.md"})
    backend = FakeBackend(reply=lambda q, _s: complete if q == "question 1" else complete.replace(DONE, ""))
    questions = [_question(1, gold_docs=["a.md"]), _question(2, gold_docs=["a.md"])]

    summary = Bench(tmp_path, questions, {"a.md": "a"}).run(backend)

    assert (summary["document_recall"], summary["citation_hit_rate"], summary["gold_docs_count"]) == (0.5, 0.5, 2)


# --- Stores ---

THREE_DOCS = {"a.md": "a", "b.md": "b", "sub/c.md": "c"}


def _assert_invalid(bench: Bench, summary: dict[str, Any], *codes: str) -> None:
    assert bench.rows() == [], "questions were scored on an unproven data basis"
    assert not set(QUALITY) & set(summary)
    assert (summary["status"], summary["valid"]) == ("invalid", False)
    assert [e["code"] for e in summary["errors"]] == list(codes)
    assert runner.exit_code(summary) != 0


def test_fresh_run_uploads_and_repeat_does_not(tmp_path):
    backend = FakeBackend()
    bench = Bench(tmp_path, [_question()], THREE_DOCS)
    (bench.docs / ".hidden").mkdir()
    (bench.docs / ".hidden" / "notes.md").write_text("not a document")
    (bench.docs / ".DS_Store").write_text("junk")

    first = bench.run(backend)
    second = bench.run(backend)

    assert backend.uploads == ["a.md", "b.md", "sub/c.md"]
    assert [d["status"] for d in backend.documents] == ["DONE"] * 3
    assert (first["valid"], second["valid"], second["content_verified"]) == (True, True, True)
    assert first["run_id"] != second["run_id"]


def test_fresh_database_with_the_same_store_id_gets_its_own_uploads(tmp_path):
    bench = Bench(tmp_path, [_question()], THREE_DOCS)
    old, new = FakeBackend(key="old"), FakeBackend(key="new")
    bench.run(old)

    summary = bench.run(new)

    assert old.stores[0]["id"] == new.stores[0]["id"]
    assert len(new.uploads) == 3
    assert summary["status"] == "completed"


def test_documents_without_a_checksum_stay_unproven_whatever_a_local_marker_says(tmp_path):
    bench = Bench(tmp_path, [_question()], THREE_DOCS)
    backend = FakeBackend()
    bench.run(backend)
    entries = {
        d["display_name"]: {**{k: d[k] for k in ("id", "created_at", "size_bytes")}, "sha256": d["content_sha256"]}
        for d in backend.documents
    }
    for name in (".uploads.bench.done", ".uploads.bench-sample.done"):
        (bench.docs / name).write_text(json.dumps({"stores": {backend.stores[0]["fs_name"]: entries}}))
    for document in backend.documents:
        document["content_sha256"] = None

    _assert_invalid(bench, bench.run(backend), *["unverified_document"] * 3)
    assert len(backend.uploads) == 3


def test_run_leaves_no_files_in_the_document_folder(tmp_path):
    bench = Bench(tmp_path, [_question()], THREE_DOCS)
    bench.run(FakeBackend())

    assert sorted(p.relative_to(bench.docs).as_posix() for p in bench.docs.rglob("*") if p.is_file()) == [*THREE_DOCS]


def test_file_changed_between_check_and_upload_is_noticed(tmp_path):
    bench = Bench(tmp_path, [_question()], THREE_DOCS)
    backend = FakeBackend()

    def change_the_next_file(name: str) -> None:
        if name == "a.md":
            (bench.docs / "b.md").write_text("x")

    backend.on_upload = change_the_next_file

    _assert_invalid(bench, bench.run(backend), "changed_document")
    assert backend.documents[1]["content_sha256"] == hashlib.sha256(b"x").hexdigest()
    assert backend.chats == []


@pytest.mark.parametrize("skip_upload", [True, False])
def test_mix_of_two_versions_of_the_files_is_no_proof(tmp_path, monkeypatch, skip_upload):
    """While the files are read they change from (A, C) over (B, C) to (B, D). (A, D) never existed."""
    bench = Bench(tmp_path, [_question()], {"a.md": "A", "c.md": "C"})
    backend = FakeBackend(reply=lambda _q, _s: answer("14"))
    bench.run(backend)
    backend.chats.clear()
    backend.documents[1]["content_sha256"] = hashlib.sha256(b"D").hexdigest()
    read_bytes = Path.read_bytes
    changes = iter([("a.md", "B"), ("c.md", "D")])

    def read_and_change(path: Path) -> bytes:
        content = read_bytes(path)
        for name, text in changes:
            (bench.docs / name).write_text(text)
        return content

    monkeypatch.setattr(Path, "read_bytes", read_and_change)

    _assert_invalid(bench, bench.run(backend, force_skip_upload=skip_upload), "docs_path_changed")
    assert backend.chats == []


@pytest.mark.parametrize("change", ["edit", "add", "remove"])
def test_files_that_change_while_others_are_uploaded_are_no_proof(tmp_path, change):
    bench = Bench(tmp_path, [_question()], {"a.md": "a"})
    backend = FakeBackend(reply=lambda _q, _s: answer("14"))
    bench.run(backend)
    backend.chats.clear()
    (bench.docs / "b.md").write_text("b")

    def change_an_indexed_file(_name: str) -> None:
        if change == "remove":
            (bench.docs / "a.md").unlink()
        else:
            (bench.docs / ("a.md" if change == "edit" else "new.md")).write_text("other")

    backend.on_upload = change_an_indexed_file

    _assert_invalid(bench, bench.run(backend), "docs_path_changed")
    assert backend.chats == []


def _add(backend: FakeBackend) -> None:
    backend.add_document(1, "new.md", content=b"new")


def _replace(backend: FakeBackend) -> None:
    backend.documents[0]["store_id"] = -1
    backend.add_document(1, "a.md", content=b"other")


def _remove(backend: FakeBackend) -> None:
    backend.documents[0]["store_id"] = -1


@pytest.mark.parametrize("change", [_add, _replace, _remove])
@pytest.mark.parametrize("moment", ["after_check", "during_questions"])
@pytest.mark.parametrize("fields", [{}, {"gold_docs": ["b.md"]}])
def test_store_that_changes_after_its_check_invalidates_the_run(tmp_path, change, moment, fields):
    backend = FakeBackend()

    def reply(_question: str, _store: int) -> str:
        if moment == "during_questions":
            change(backend)
        return answer("14", {"title": "b.md"})

    backend.reply = reply
    if moment == "after_check":
        # The first list is taken before the uploads, the second one is the check.
        backend.after_list = lambda number: change(backend) if number == 2 else None
    bench = Bench(tmp_path, [_question(**fields)], THREE_DOCS)

    summary = bench.run(backend)

    assert (summary["status"], summary["valid"], summary["content_verified"]) == ("invalid", False, False)
    assert [e["code"] for e in summary["errors"]] == ["store_changed"]
    assert not set(QUALITY) & set(summary)
    assert summary["diagnostics"]["count"] == 1
    assert [row["content_verified"] for row in bench.rows()] == [False]
    assert runner.exit_code(summary) == 2


def test_store_that_cannot_be_checked_after_the_questions_invalidates_the_run(tmp_path, monkeypatch):
    backend = FakeBackend(reply=lambda _q, _s: answer("14"))
    handle = backend.handle

    def fail_later(request: httpx.Request) -> httpx.Response:
        if backend.chats and "/documents/" in request.url.path:
            return httpx.Response(401)
        return handle(request)

    monkeypatch.setattr(backend, "handle", fail_later)
    summary = Bench(tmp_path, [_question()], THREE_DOCS).run(backend)

    assert (summary["valid"], [e["code"] for e in summary["errors"]]) == (False, ["backend_error"])


@pytest.mark.parametrize("value", ["", "  ", None])
@pytest.mark.parametrize("key", ["docs_path", "docs_path_per_store"])
def test_empty_path_never_means_the_current_folder(tmp_path, monkeypatch, key, value):
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (elsewhere / "private.md").write_text("private")
    monkeypatch.chdir(elsewhere)
    backend = FakeBackend(reply=lambda _q, _s: answer("14"))
    side = key == "docs_path_per_store"
    options = {key: {"side": value} if side else value}
    bench = Bench(tmp_path, [_question(store="side" if side else None)], {"a.md": "a"}, options)

    _assert_invalid(bench, bench.run(backend), "store_empty")
    assert backend.uploads == []


def _one_store_with_two_names(tmp_path: Path, order: int, side_path: Path | None) -> tuple[Bench, FakeBackend]:
    """The default store and the numeric ID 1 are the same store."""
    backend = FakeBackend(reply=lambda _q, _s: answer("14"))
    backend.stores.append({"id": 1, "display_name": "bench", "fs_name": "fileSearchStores/one"})
    questions = [_question(1), _question(2, store=1)][::order]
    options = {"docs_path_per_store": {"1": str(side_path)}} if side_path else {}
    return Bench(tmp_path, questions, THREE_DOCS, options), backend


@pytest.mark.parametrize("order", [1, -1])
def test_contradicting_paths_for_one_store_are_rejected_in_any_order(tmp_path, order):
    side = tmp_path / "side"
    side.mkdir()
    (side / "x.md").write_text("x")
    bench, backend = _one_store_with_two_names(tmp_path, order, side)

    _assert_invalid(bench, bench.run(backend), "conflicting_docs_path")
    assert backend.uploads == []


@pytest.mark.parametrize("order", [1, -1])
@pytest.mark.parametrize(
    ("asked", "side_paths"),
    [
        pytest.param(["bench", 1], {"bench": "B", "1": "A"}, id="main-name-and-id"),
        pytest.param([None, "bench"], {"bench": "B"}, id="main-name-against-docs-path"),
        pytest.param([None, 1], {1: "B"}, id="numeric-key"),
        pytest.param([None, None], {"1": "B"}, id="id-that-no-question-uses"),
        pytest.param([None, None], {"real name": "B"}, id="name-that-no-question-uses"),
    ],
)
def test_every_path_configured_for_a_store_counts(tmp_path, order, asked, side_paths):
    backend = FakeBackend(reply=lambda _q, _s: answer("14"))
    real_name = "real name" if "real name" in side_paths else "bench"
    backend.stores.append({"id": 1, "display_name": real_name, "fs_name": "fileSearchStores/one"})
    other = tmp_path / "other"
    other.mkdir()
    (other / "a.md").write_text("other")
    paths = {"A": str(tmp_path / "docs"), "B": str(other)}
    options: dict[str, Any] = {"store_id": 1, "docs_path_per_store": {k: paths[v] for k, v in side_paths.items()}}
    if "A" in side_paths.values():
        options["docs_path"] = None
    questions = [_question(n, store=store) for n, store in enumerate(asked, 1)][::order]
    bench = Bench(tmp_path, questions, {"a.md": "a"}, options)

    _assert_invalid(bench, bench.run(backend), "conflicting_docs_path")
    assert (backend.uploads, backend.chats) == ([], [])

    bench.options["docs_path_per_store"] = dict.fromkeys(side_paths, paths["A"])
    assert bench.run(backend)["status"] == "completed", "one path under several names is no conflict"


@pytest.mark.parametrize("limit", [1, 2])
@pytest.mark.parametrize("asked", [[1, "bench"], ["bench", 1]], ids=["id-first", "name-first"])
@pytest.mark.parametrize(
    ("main", "side", "code"),
    [
        ("99-days", "docs", "conflicting_docs_path"),
        ("missing", "docs", "docs_path_missing"),
        ("docs", "99-days", "conflicting_docs_path"),
        ("docs", "missing", "docs_path_missing"),
        ("docs", "docs", None),
        ("link", "docs", None),
        ("docs", "link", None),
    ],
)
@pytest.mark.parametrize("side_name", ["bench", "1", "real name"])
def test_question_limit_hides_no_path_of_a_used_store(tmp_path, limit, asked, main, side, code, side_name):
    """The store has the ID 1, the name of the benchmark and maybe another display name."""
    backend = FakeBackend(reply=lambda _q, _s: answer("14"))
    display_name = "real name" if side_name == "real name" else "bench"
    backend.stores.append({"id": 1, "display_name": display_name, "fs_name": "fileSearchStores/one"})
    backend.add_document(1, "a.md", content=b"14 days")
    options = {
        "store_id": 1,
        "docs_path": str(tmp_path / main),
        "docs_path_per_store": {side_name: str(tmp_path / side)},
    }
    bench = Bench(tmp_path, [_question(n, store=s) for n, s in enumerate(asked, 1)], {"a.md": "14 days"}, options)
    (tmp_path / "99-days").mkdir()
    (tmp_path / "99-days" / "a.md").write_text("99 days")
    (tmp_path / "link").symlink_to(bench.docs)

    summary = bench.run(backend, limit=limit)

    if code:
        _assert_invalid(bench, summary, code)
        assert runner.exit_code(summary) == 2
    else:
        assert (summary["status"], summary["content_verified"]) == ("completed", True)
    assert (len(backend.chats), backend.uploads) == (0 if code else limit, [])


@pytest.mark.parametrize("limit", [1, 2])
@pytest.mark.parametrize(
    ("names", "asked", "side_name", "used"),
    [
        pytest.param({1: "bench", 2: "1"}, ["bench", "1"], "1", {1: "docs", 2: "side"}, id="name-is-another-id"),
        pytest.param({7: "bench", 5: "7"}, ["bench", None], "7", {7: "docs"}, id="unused-name-is-the-main-id"),
        pytest.param({2: "dup", 3: "dup"}, [3, 3], "dup", {3: "side"}, id="shared-name"),
    ],
)
def test_name_of_one_store_is_not_taken_for_another(tmp_path, limit, names, asked, side_name, used):
    backend = FakeBackend(reply=lambda _q, _s: answer("14"))
    backend.stores += [{"id": n, "display_name": d, "fs_name": f"fileSearchStores/{n}"} for n, d in names.items()]
    for store_id, folder in used.items():
        backend.add_document(store_id, "a.md", content=folder.encode())
    options = {"docs_path_per_store": {side_name: str(tmp_path / "side")}}
    bench = Bench(tmp_path, [_question(n, store=s) for n, s in enumerate(asked, 1)], {"a.md": "docs"}, options)
    (tmp_path / "side").mkdir()
    (tmp_path / "side" / "a.md").write_text("side")

    assert (bench.run(backend, limit=limit)["status"], backend.uploads) == ("completed", [])


@pytest.mark.parametrize(
    ("key", "other_name"),
    [
        pytest.param(1, "1", id="id-although-another-store-has-the-name"),
        pytest.param("1", "other", id="name-that-no-store-has"),
    ],
)
def test_question_beyond_the_limit_hides_no_path_of_store_1(tmp_path, key, other_name):
    backend = FakeBackend(reply=lambda _q, _s: answer("14"))
    for number, name in ((1, "bench"), (5, other_name)):
        backend.stores.append({"id": number, "display_name": name, "fs_name": f"fileSearchStores/{number}"})
    (tmp_path / "side").mkdir()
    (tmp_path / "side" / "a.md").write_text("side")
    options = {"docs_path_per_store": {"1": str(tmp_path / "side")}}
    bench = Bench(tmp_path, [_question(1), _question(2, store=key)], {"a.md": "docs"}, options)

    _assert_invalid(bench, bench.run(backend, limit=1), "conflicting_docs_path")


@pytest.mark.parametrize("main_store", [{"store_id": 1}, {}])
def test_paths_of_stores_that_no_question_uses_do_not_matter(tmp_path, main_store):
    backend = FakeBackend(reply=lambda _q, _s: answer("14"))
    for number, name in ((1, "bench"), (2, "side"), (3, "third")):
        backend.stores.append({"id": number, "display_name": name, "fs_name": f"fileSearchStores/{number}"})
    options = {
        **main_store,
        "docs_path": str(tmp_path / "missing"),
        "docs_path_per_store": {"2": str(tmp_path / "docs"), "third": str(tmp_path / "missing")},
    }
    bench = Bench(tmp_path, [_question(store="side")], {"a.md": "14 days"}, options)

    assert bench.run(backend)["status"] == "completed"
    assert {d["store_id"] for d in backend.documents} == {2}


@pytest.mark.parametrize("order", [1, -1])
def test_path_that_does_not_exist_is_an_error_in_any_order(tmp_path, order):
    bench, backend = _one_store_with_two_names(tmp_path, order, tmp_path / "docs" / "missing" / "..")

    _assert_invalid(bench, bench.run(backend), "docs_path_missing")
    assert backend.uploads == []


@pytest.mark.parametrize("order", [1, -1])
@pytest.mark.parametrize("same_path", [True, False])
def test_second_name_of_a_store_shares_its_proof_in_any_order(tmp_path, order, same_path):
    docs = tmp_path / "docs"
    bench, backend = _one_store_with_two_names(tmp_path, order, docs / "sub" / ".." if same_path else None)

    summary = bench.run(backend)

    assert (summary["status"], summary["content_verified"]) == ("completed", True)
    assert [row["content_verified"] for row in bench.rows()] == [True, True]
    assert {row["store_display_name"] for row in bench.rows()} == {"bench"}
    assert backend.uploads == ["a.md", "b.md", "sub/c.md"]


def test_changed_file_invalidates_the_run(tmp_path):
    backend = FakeBackend()
    bench = Bench(tmp_path, [_question()], THREE_DOCS)
    bench.run(backend)
    (bench.docs / "b.md").write_text("x")  # same size, other content

    summary = bench.run(backend)

    _assert_invalid(bench, summary, "changed_document")
    assert summary["errors"][0]["document"] == "b.md"
    assert len(backend.chats) == 1


def test_missing_document_is_restored(tmp_path):
    backend = FakeBackend()
    bench = Bench(tmp_path, [_question()], THREE_DOCS)
    bench.run(backend)
    backend.documents[1]["store_id"] = -1  # deleted in the backend

    summary = bench.run(backend)

    assert len(backend.uploads) == 4, "the missing document was not uploaded again"
    assert backend.uploads == ["a.md", "b.md", "sub/c.md", "b.md"]
    assert summary["status"] == "completed"


@pytest.mark.parametrize("in_config", [True, False])
def test_skip_upload_still_checks_the_store(tmp_path, in_config):
    backend = FakeBackend()
    bench = Bench(tmp_path, [_question()], THREE_DOCS)
    bench.run(backend)
    skip: dict[str, Any] = {} if in_config else {"force_skip_upload": True}
    bench.options = {"skip_upload": in_config}
    assert bench.run(backend, **skip)["count"] == 1
    backend.documents[1]["store_id"] = -1

    _assert_invalid(bench, bench.run(backend, **skip), "missing_document")
    assert len(backend.uploads) == 3


@pytest.mark.parametrize(
    ("name", "status", "code"),
    [
        ("other.md", "DONE", "unexpected_document"),
        ("a.md", "DONE", "duplicate_document"),
    ],
)
def test_other_documents_in_the_store_invalidate_the_run(tmp_path, name, status, code):
    backend = FakeBackend()
    bench = Bench(tmp_path, [_question()], THREE_DOCS)
    bench.run(backend)
    backend.add_document(1, name, status)

    _assert_invalid(bench, bench.run(backend), code)


def test_document_that_is_not_indexed_yet_invalidates_the_run(tmp_path):
    backend = FakeBackend()
    bench = Bench(tmp_path, [_question()], THREE_DOCS)
    bench.run(backend)
    backend.documents[0]["status"] = "RUNNING"

    _assert_invalid(bench, bench.run(backend), "document_not_ready")


def test_store_without_docs_path_is_only_a_diagnostic_run(tmp_path):
    backend = FakeBackend(reply=lambda _q, _s: answer("14", {"title": "a.md"}))
    bench = Bench(tmp_path, [_question(gold_docs=["a.md"])], {}, {"docs_path": None})
    _assert_invalid(bench, bench.run(backend), "store_empty")
    backend.add_document(1, "a.md")

    summary = bench.run(backend)

    assert summary["valid"] is False, "nothing proves the content of the store"
    assert not set(QUALITY) & set(summary)
    assert (summary["status"], summary["content_verified"]) == ("unverified", False)
    assert [(e["code"], e["store"]) for e in summary["errors"]] == [("unverified_store", "bench")]
    assert (summary["diagnostics"]["em"], summary["diagnostics"]["citation_hit_rate"]) == (1, 1)
    assert [row["content_verified"] for row in bench.rows()] == [False]
    assert runner.exit_code(summary) == 2


def test_one_unverified_side_store_invalidates_the_whole_run(tmp_path):
    backend = FakeBackend(reply=lambda _q, _s: answer("14"))
    backend.stores.append({"id": 77, "display_name": "side", "fs_name": "fileSearchStores/side"})
    backend.add_document(77, "x.md")
    bench = Bench(tmp_path, [_question(1), _question(2, store="side")], {"a.md": "a"})

    summary = bench.run(backend)

    assert summary["valid"] is False
    assert not set(QUALITY) & set(summary)
    assert [e["store"] for e in summary["errors"]] == ["side"]
    assert [row["content_verified"] for row in bench.rows()] == [True, False]


def test_upload_errors_leave_no_quality_run_and_no_old_results(tmp_path):
    backend = FakeBackend()
    bench = Bench(tmp_path, [_question()], THREE_DOCS)
    bench.run(FakeBackend(key="earlier"))
    assert bench.rows()

    summary = bench.run(backend, max_upload_mb=0)

    _assert_invalid(bench, summary, *["upload_failed"] * 3)
    assert not (bench.out / "results.csv").exists()
    assert backend.chats == []


def test_one_failed_document_is_enough_and_can_be_uploaded_again(tmp_path):
    backend = FakeBackend(index_status=lambda name: "ERROR" if name == "b.md" else "DONE")
    bench = Bench(tmp_path, [_question()], THREE_DOCS)

    _assert_invalid(bench, bench.run(backend), "upload_failed")
    assert backend.chats == []

    backend.index_status = lambda _name: "DONE"
    assert bench.run(backend)["status"] == "completed"
    assert backend.uploads == ["a.md", "b.md", "sub/c.md", "b.md"]


@pytest.mark.parametrize("docs_path", [True, False])
@pytest.mark.parametrize("name", ["extra.md", "b.md"])
@pytest.mark.parametrize("unsettled", [True, None])
def test_failed_upload_that_may_still_be_indexed_invalidates_the_run(tmp_path, docs_path, name, unsettled):
    """An older backend does not send the field (None). A settled failure is no obstacle."""
    backend = FakeBackend(reply=lambda _q, _s: answer("14"))
    bench = Bench(tmp_path, [_question()], THREE_DOCS)
    bench.run(backend)
    failed = backend.add_document(1, name, "ERROR", b"x")
    assert bench.run(backend)["valid"] is True

    if unsettled is None:
        del failed["indexing_unsettled"]
    else:
        failed["indexing_unsettled"] = unsettled
    if not docs_path:
        bench.options["docs_path"] = None
    backend.chats.clear()

    _assert_invalid(bench, bench.run(backend), "unsettled_document")
    assert (backend.chats, len(backend.uploads)) == ([], 3)


def test_upload_that_becomes_unsettled_during_the_questions_invalidates_the_run(tmp_path):
    backend = FakeBackend()

    def reply(_question: str, _store: int) -> str:
        backend.add_document(1, "late.md", "ERROR", b"x")["indexing_unsettled"] = True
        return answer("14")

    backend.reply = reply
    summary = Bench(tmp_path, [_question()], THREE_DOCS).run(backend)

    assert (summary["valid"], [e["code"] for e in summary["errors"]]) == (False, ["unsettled_document"])


def test_unsettled_upload_does_not_hide_another_change_of_the_store(tmp_path):
    backend = FakeBackend()

    def reply(_question: str, _store: int) -> str:
        backend.add_document(1, "late.md", "ERROR", b"x")["indexing_unsettled"] = True
        backend.add_document(1, "new.md", content=b"new")
        return answer("14")

    backend.reply = reply
    summary = Bench(tmp_path, [_question()], THREE_DOCS).run(backend)

    assert sorted(e["code"] for e in summary["errors"]) == ["store_changed", "unsettled_document"]


def test_gold_document_must_be_in_the_store(tmp_path):
    bench = Bench(tmp_path, [_question(gold_docs=["policy.md"])], {name: name for name in SAME_NAME})
    _assert_invalid(bench, bench.run(FakeBackend()), "invalid_gold_document")

    bench.questions = [_question(gold_docs=["other.md"])]
    _assert_invalid(bench, bench.run(FakeBackend(key="b")), "invalid_gold_document")


def test_parallel_questions_fill_a_side_store_once(tmp_path):
    side = tmp_path / "side"
    side.mkdir()
    for name in ("x.md", "y.md"):
        (side / name).write_text(name)
    both_uploading = threading.Barrier(2)

    def meet(_name: str) -> None:
        # Passes at once if two threads upload, otherwise the barrier breaks and stays open.
        try:
            both_uploading.wait(timeout=0.3)
        except threading.BrokenBarrierError:
            pass

    backend = FakeBackend()
    questions = [_question(i, store="side") for i in range(2)]
    options = {"docs_path_per_store": {"side": str(side)}, "concurrency": 2, "docs_path": None}
    backend.stores.append({"id": 77, "display_name": "bench", "fs_name": "fileSearchStores/main"})
    backend.on_upload = meet
    summary = Bench(tmp_path, questions, {}, options).run(backend)

    assert sorted(backend.uploads) == ["x.md", "y.md"]
    assert summary["count"] == 2


# --- SSE completeness ---

BACKPRESSURE = 'data: {"type": "error", "code": "stream_backpressure", "status": 503, "errorText": "slow"}\n\n'


@pytest.mark.parametrize(
    ("body", "status"),
    [
        pytest.param("", "incomplete_stream", id="empty-body"),
        pytest.param(delta("14"), "incomplete_stream", id="clean-eof"),
        pytest.param(delta("14") + DONE, "incomplete_stream", id="no-finish"),
        pytest.param(delta("14") + FINISH, "incomplete_stream", id="no-done"),
        pytest.param(delta("14") + "data: {broken\n\n" + FINISH + DONE, "sse_parse_error", id="broken-json"),
        pytest.param(delta("14") + "data: 7\n\n" + FINISH + DONE, "sse_parse_error", id="not-an-object"),
        pytest.param(delta("14") + delta(None) + FINISH + DONE, "sse_parse_error", id="delta-without-text"),
        pytest.param(delta("14") + BACKPRESSURE + DONE, "sse_error_stream_backpressure", id="backpressure"),
        pytest.param(delta("14") + BACKPRESSURE + FINISH + DONE, "sse_error_stream_backpressure", id="error-first"),
        pytest.param(FINISH + delta("14") + DONE, "sse_order_error", id="delta-after-finish"),
        pytest.param(delta("14") + FINISH[:-1] + DONE, "sse_parse_error", id="no-blank-line-before-done"),
        pytest.param(delta("14") + FINISH + DONE[:-1], "incomplete_stream", id="cut-off-done"),
        pytest.param(delta("14") + FINISH + DONE[:-2], "incomplete_stream", id="done-without-line-end"),
        pytest.param(delta("14") + FINISH[:-1], "incomplete_stream", id="cut-off-finish"),
        pytest.param(
            delta("14") + 'data: {"delta": " 15"}\n\n' + FINISH + DONE, "sse_parse_error", id="delta-without-type"
        ),
        pytest.param(delta("14") + 'data: {"type": 7}\n\n' + FINISH + DONE, "sse_parse_error", id="type-no-text"),
        pytest.param(
            delta("14") + 'data: {"type": "source-document", "title": ["a.md"]}\n\n' + FINISH + DONE,
            "sse_parse_error",
            id="damaged-source",
        ),
        pytest.param(
            delta("14") + 'data: {"type": "finish", "finishReason": "length"}\n\n' + DONE, "finish_length", id="cut-off"
        ),
    ],
)
def test_incomplete_stream_is_an_error_without_points(tmp_path, body, status):
    refusal = body.replace("14", "I do not know.")
    backend = FakeBackend(reply=lambda q, _s: body if q == "question 1" else refusal)
    questions = [_question(1, gold_docs=["a.md"]), _question(2, answer="", unanswerable=True)]
    bench = Bench(tmp_path, questions, {"a.md": "a"})

    summary = bench.run(backend)

    first, second = bench.rows()
    assert (summary["error_rate"], summary["em"], summary["f1"]) == (1.0, 0, 0)
    assert (summary["citation_hit_rate"], summary["refusal_rate"]) == (0, 0)
    assert (first["em"], first["f1"], first["citation_hit"], second["refusal_ok"]) == (0, 0, 0, 0)
    assert (first["status"], second["status"]) == (status, status)
    if "14" in body.split(FINISH.strip())[0]:
        assert first["pred_answer"] == "14"  # kept for diagnosis
    assert runner.exit_code(summary) == 1
    assert len(backend.chats) == 2, "an error inside the stream must not be retried"


def test_citation_before_a_stream_error_earns_nothing(tmp_path):
    body = answer("14", {"title": "a.md"}).replace(FINISH, BACKPRESSURE)
    bench = Bench(tmp_path, [_question(gold_docs=["a.md"])], {"a.md": "a"})

    summary = bench.run(FakeBackend(reply=lambda _q, _s: body))

    assert summary["citation_hit_rate"] == 0
    assert summary["document_recall"] == 0


def test_complete_control_stream_scores_fully(tmp_path):
    bench = Bench(tmp_path, [_question()], {"a.md": "a"})
    summary = bench.run(FakeBackend(reply=lambda _q, _s: ": keepalive 1\n\n" + answer("14")))

    assert (summary["em"], summary["f1"], summary["error_rate"]) == (1.0, 1.0, 0)


def test_data_lines_of_one_event_belong_together(tmp_path):
    finish = "event: message\n" + FINISH.strip().replace(", ", ",\ndata: ", 1) + "\n\n"
    assert finish.count("data:") == 2
    body = delta("14").replace("data: ", "data:") + ": keepalive\n\n" + finish + DONE
    bench = Bench(tmp_path, [_question()], {"a.md": "a"})

    summary = bench.run(FakeBackend(reply=lambda _q, _s: body.replace("\n", "\r\n")))

    assert (bench.rows()[0]["status"], summary["em"]) == ("ok", 1.0)


class _HangingStream(httpx.AsyncByteStream):
    """Sends `body`, and then hangs while it is read further or closed."""

    def __init__(self, body: str, hang_on_close: bool = False) -> None:
        self._body = body
        self._hang_on_close = hang_on_close

    async def __aiter__(self) -> AsyncIterator[bytes]:
        yield self._body.encode()
        await asyncio.Event().wait()

    async def aclose(self) -> None:
        if self._hang_on_close:
            await asyncio.Event().wait()


def test_timeout_keeps_text_and_citations_without_points(tmp_path):
    received = delta("14") + source_frames({"title": "a.md"}, stores={})
    backend = FakeBackend(reply=lambda _q, _s: httpx.Response(200, stream=_HangingStream(received)))
    bench = Bench(tmp_path, [_question(gold_docs=["a.md"])], {"a.md": "a"})

    summary = bench.run(backend, timeout=0.2)

    row = bench.rows()[0]
    assert (row["status"], row["pred_answer"]) == ("timeout", "14")
    assert [(c["title"], c["resolution"]) for c in row["citations"]] == [("a.md", "resolved")]
    assert (row["em"], row["citation_hit"], row["document_recall"]) == (0, 0, 0)
    assert (summary["em"], summary["citation_hit_rate"], summary["document_recall"]) == (0, 0, 0)


@pytest.mark.parametrize(
    ("code", "body", "status"),
    [
        (200, answer("14"), "ok"),
        (200, delta("14") + "data: 7\n\n", "sse_parse_error"),
        (400, "", "http_error_400"),
    ],
)
def test_hanging_close_does_not_change_the_outcome(tmp_path, monkeypatch, code, body, status):
    monkeypatch.setattr(runner, "CLOSE_TIMEOUT_S", 0.2)
    backend = FakeBackend(reply=lambda _q, _s: httpx.Response(code, stream=_HangingStream(body, hang_on_close=True)))
    bench = Bench(tmp_path, [_question()], {"a.md": "a"})

    bench.run(backend, timeout=30)

    row = bench.rows()[0]
    assert row["status"] == status
    assert row["pred_answer"] == ("14" if body else "")
    assert row["total_ms"] - row["latency_ms"] >= 150, "closing is not part of the latency"
    assert row["total_ms"] < 5000


def test_exit_code_tells_complete_faulty_and_invalid_runs_apart():
    assert runner.exit_code({"valid": True, "error_count": 0}) == 0
    assert runner.exit_code({"valid": True, "error_count": 1}) == 1
    assert runner.exit_code({"valid": False}) == 2


# --- Summary, retries and configuration ---


def _sample_bench(tmp_path: Path) -> Bench:
    questions = [json.loads(x) for x in (BENCHMARK_DIR / "datasets/sample/questions.jsonl").read_text().splitlines()]
    docs = {p.name: p.read_text() for p in (BENCHMARK_DIR / "datasets/sample/docs").glob("*.md")}
    return Bench(tmp_path, questions, docs)


@pytest.mark.parametrize("fail_q1", [False, True])
def test_denominators_of_a_perfect_sample_run(tmp_path, fail_q1):
    bench = _sample_bench(tmp_path)
    by_text = {q["question"]: q for q in bench.questions}

    def reply(text: str, _store: int) -> str:
        question = by_text[text]
        if fail_q1 and question["id"] == "q1":
            return delta(question["answer"])
        if question.get("unanswerable"):
            return answer("The documents do not specify this.")
        return answer(question["answer"], {"title": question["gold_docs"][0]})

    summary = bench.run(FakeBackend(reply=reply))

    right = 5 if fail_q1 else 6
    assert (summary["count"], summary["answerable_count"], summary["unanswerable_count"]) == (8, 6, 2)
    assert (summary["em"], summary["f1"]) == (pytest.approx(right / 6), pytest.approx(right / 6))
    assert summary["em_all_questions"] == pytest.approx(right / 8)
    assert (summary["citation_hit_count"], summary["gold_docs_count"]) == (right, 6)
    assert (summary["refusal_ok_count"], summary["refusal_rate"]) == (2, 1.0)
    assert (summary["error_count"], summary["error_rate"]) == (8 - right - 2, (8 - right - 2) / 8)
    assert [row["id"] for row in bench.rows()] == [f"q{i}" for i in range(1, 9)]


def test_unclear_refusal_scores_zero_and_is_counted(tmp_path):
    text = "I cannot answer definitively, but the salary is 100,000 euros."
    bench = Bench(tmp_path, [_question(answer="", unanswerable=True)], {"a.md": "a"})
    summary = bench.run(FakeBackend(reply=lambda _q, _s: answer(text)))

    assert (summary["refusal_rate"], summary["refusal_unclear_count"], summary["em"]) == (0, 1, None)


def _codes(*codes: int, headers: dict[str, str] | None = None) -> Any:
    remaining = list(codes)

    def reply(_question: str, _store: int) -> str | httpx.Response:
        code = remaining.pop(0)
        return answer("14") if code == 200 else httpx.Response(code, headers=headers)

    return reply


@pytest.mark.parametrize(
    ("codes", "retry_after", "expected_waits", "status"),
    [
        ((503, 200), None, [2.0], "ok"),
        ((429, 503, 200), None, [2.0, 4.0], "ok"),
        ((429, 200), "60", [60.0], "ok"),
        ((429, 429, 200), "60", [60.0, 60.0], "ok"),
        ((429, 429, 429), "60", [60.0, 60.0], "http_error_429"),
        ((429,), "3600", [], "http_error_429"),
        ((503,), "Wed, 21 Oct 2099 07:28:00 GMT", [], "http_error_503"),
        ((503, 200), "Wed, 21 Oct 2015 07:28:00 GMT", [0.0], "ok"),
        ((400,), None, [], "http_error_400"),
    ],
)
def test_chat_retries_are_bounded_and_follow_retry_after(tmp_path, waits, codes, retry_after, expected_waits, status):
    headers = {"Retry-After": retry_after} if retry_after else None
    backend = FakeBackend(reply=_codes(*codes, headers=headers))
    bench = Bench(tmp_path, [_question()], {"a.md": "a"})

    summary = bench.run(backend)

    row = bench.rows()[0]
    assert waits == expected_waits
    assert (row["status"], row["attempts"], len(backend.chats)) == (status, len(codes), len(codes))
    assert (row["wait_ms"], summary["total_wait_ms"]) == (sum(expected_waits) * 1000, sum(expected_waits) * 1000)
    assert row["total_ms"] >= row["latency_ms"] > 0
    assert summary["error_rate"] == (0 if status == "ok" else 1)


def test_retry_budget_covers_all_waits_of_a_request_together(tmp_path, waits, monkeypatch):
    backend = FakeBackend(reply=_codes(429, 429, 200, headers={"Retry-After": "1"}))
    client = backend.client()
    client.retry_budget_s = 1.7
    monkeypatch.setattr(backend, "client", lambda: client)
    bench = Bench(tmp_path, [_question()], {"a.md": "a"})

    bench.run(backend)

    assert (bench.rows()[0]["status"], len(backend.chats), waits) == ("http_error_429", 2, [1.0])


def test_latency_covers_only_complete_answers(tmp_path):
    backend = FakeBackend(reply=lambda q, _s: delta("14") if q == "question 3" else answer("14"))
    bench = Bench(tmp_path, [_question(i) for i in (1, 2, 3)], {"a.md": "a"})
    bench.run(backend)
    rows = bench.rows()
    for row, latency in zip(rows, (100.0, 200.0, 10_000.0)):
        row["latency_ms"] = row["total_ms"] = latency

    summary = runner._summarize(rows)

    assert (summary["avg_latency_ms"], summary["p95_latency_ms"]) == (150, pytest.approx(195))
    assert summary["avg_total_ms"] == pytest.approx(10_300 / 3)


@pytest.mark.parametrize(("timeout", "expected"), [(None, 60.0), (7, 7)])
def test_timeout_is_effective_by_default(tmp_path, monkeypatch, timeout, expected):
    seen: list[Any] = []
    backend = FakeBackend(reply=lambda _q, _s: answer("14"))
    handle = backend.handle

    def record(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/chat"):
            seen.append(request.extensions["timeout"]["read"])
        return handle(request)

    monkeypatch.setattr(backend, "handle", record)
    Bench(tmp_path, [_question()], {"a.md": "a"}).run(backend, timeout=timeout)

    assert seen == [expected]


@pytest.mark.parametrize(
    ("override", "in_question", "in_config", "expected"),
    [
        ("cli", "question", "config", "cli"),
        (None, "question", "config", "question"),
        (None, None, "config", "config"),
        (None, None, None, None),
    ],
)
def test_model_precedence_and_effective_model(tmp_path, override, in_question, in_config, expected):
    backend = FakeBackend(reply=lambda _q, _s: answer("14"))
    bench = Bench(tmp_path, [_question(model=in_question)], {"a.md": "a"}, {"model": in_config})

    summary = bench.run(backend, model=override)

    row = bench.rows()[0]
    assert (backend.chats[0].get("model"), row["model_requested"]) == (expected, expected)
    assert (row["model"], summary["models_used"]) == ("gemini-2.5-flash", ["gemini-2.5-flash"])


def test_options_without_effect_are_not_reported_as_configuration(tmp_path):
    backend = FakeBackend(reply=lambda _q, _s: answer("14"))
    bench = Bench(tmp_path, [_question()], {"a.md": "a"}, {"top_k": 50, "language": "de"})

    summary = bench.run(backend)

    assert set(backend.chats[0]) == {"question", "storeIds"}
    assert summary["ignored_options"] == ["top_k", "language"]
    assert not {"top_k", "language"} & (set(summary) | set(bench.rows()[0]))


@pytest.mark.parametrize(
    ("questions", "code"),
    [([], "no_questions"), ([_question(), _question()], "duplicate_question_id"), ([{"id": "q1"}], "invalid_question")],
)
def test_unusable_question_file_is_invalid(tmp_path, questions, code):
    bench = Bench(tmp_path, questions, {"a.md": "a"})
    _assert_invalid(bench, bench.run(FakeBackend()), code)


@pytest.fixture
def start(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Callable[..., dict[str, Any]]:
    """Run main() in a folder with old results and return the new summary."""
    out = tmp_path / "out"
    out.mkdir()
    (out / "results.jsonl").write_text("{}\n")
    (out / "results.csv").write_text("id\n")
    (out / "summary.json").write_text('{"valid": true, "em": 1.0}')

    def run(*arguments: str, config: Any = None) -> dict[str, Any]:
        path = BENCHMARK_DIR / "benchmarks.yml"
        if config is not None:
            path = tmp_path / "benchmarks.yml"
            path.write_text(config if isinstance(config, str) else json.dumps(config))
        monkeypatch.setattr(sys, "argv", ["bench", "--config", str(path), "--out-dir", str(out), *arguments])
        assert runner.main() == 2
        assert not (out / "results.jsonl").exists() and not (out / "results.csv").exists()
        summary = json.loads((out / "summary.json").read_text())
        assert (summary["status"], summary["valid"]) == ("invalid", False)
        assert "em" not in summary
        return summary

    return run


TOKEN = ("--token", "test")
SAMPLE = {"display_name": "bench", "questions": "questions.jsonl"}


@pytest.mark.parametrize(
    ("arguments", "config", "code"),
    [
        pytest.param((), None, "auth_missing", id="no-auth"),
        pytest.param((*TOKEN, "--bench", "unknown"), None, "invalid_config", id="unknown-bench"),
        pytest.param((*TOKEN, "--config", "/missing.yml"), None, "invalid_config", id="no-config"),
        pytest.param(TOKEN, "a: [", "invalid_config", id="broken-yaml"),
        pytest.param(TOKEN, "[]", "invalid_config", id="no-mapping"),
        pytest.param(TOKEN, {"sample": None}, "invalid_config", id="empty-bench"),
        pytest.param(TOKEN, {"sample": {"display_name": "bench"}}, "invalid_config", id="no-questions"),
        pytest.param(TOKEN, {"sample": {**SAMPLE, "docs_path": 7}}, "invalid_config", id="path-is-a-number"),
        pytest.param(
            TOKEN, {"sample": {**SAMPLE, "docs_path_per_store": {"side": []}}}, "invalid_config", id="side-is-a-list"
        ),
        pytest.param(TOKEN, {"sample": {**SAMPLE, "docs_path_per_store": "x"}}, "invalid_config", id="no-side-map"),
        pytest.param(TOKEN, {"sample": {**SAMPLE, "concurrency": "x"}}, "invalid_config", id="no-number"),
        pytest.param(TOKEN, "sample: {questions: q.jsonl, concurrency: .inf}", "invalid_config", id="infinite"),
        pytest.param(TOKEN, {"sample": {**SAMPLE, "max_questions": "many"}}, "invalid_config", id="max-is-a-word"),
        pytest.param(
            TOKEN,
            "sample: {questions: q.jsonl, docs_path_per_store: {1: a, '1': b}}",
            "invalid_config",
            id="same-side-key-twice",
        ),
        pytest.param((*TOKEN, "--timeout", "1s"), None, "invalid_arguments", id="timeout-with-unit"),
        pytest.param((*TOKEN, "--limit", "1.5"), None, "invalid_arguments", id="limit-is-no-integer"),
        pytest.param((*TOKEN, "--timeout"), None, "invalid_arguments", id="missing-value"),
        pytest.param((*TOKEN, "--skip-uploads"), None, "invalid_arguments", id="unknown-option"),
        pytest.param(("--m", "x"), None, "invalid_arguments", id="ambiguous-option"),
        pytest.param(
            (*TOKEN, "--base-url", "http://127.0.0.1:bad"),
            {"sample": {**SAMPLE, "questions": str(BENCHMARK_DIR / "datasets" / "sample" / "questions.jsonl")}},
            "backend_error",
            id="bad-url",
        ),
        pytest.param(
            ("--email", "a@example.com", "--base-url", "http://127.0.0.1:bad"), None, "auth_failed", id="bad-login-url"
        ),
        pytest.param(
            TOKEN,
            {"sample": {**SAMPLE, "docs_path_per_store": {"side": None}}},
            "invalid_questions",  # the empty side path is fine, so the run gets this far
            id="side-is-null",
        ),
    ],
)
def test_failed_start_replaces_the_old_results(start, arguments, config, code):
    assert [e["code"] for e in start(*arguments, config=config)["errors"]] == [code]


@pytest.mark.parametrize("token", ["s3cret\nx", "s3cret\u20ac", " "])
def test_token_that_cannot_be_sent_is_not_quoted(start, capsys, token):
    summary = start("--token", token)

    assert [e["code"] for e in summary["errors"]] == ["auth_failed"]
    assert "s3cret" not in json.dumps(summary) + capsys.readouterr().err


def _old_results(folder: Path) -> Path:
    folder.mkdir(parents=True)
    (folder / "results.jsonl").write_text("{}\n")
    (folder / "summary.json").write_text('{"valid": true}')
    return folder


@pytest.mark.parametrize(
    ("arguments", "folder"),
    [
        (["--timeout", "1s", "--out-dir=given"], "given"),
        (["--limit", "x", "--out", "given"], "given"),
        (["--limit", "x"], "artifacts/benchmarks/sample"),
        (["--limit", "x", "--bench", "other"], "artifacts/benchmarks/other"),
    ],
)
def test_wrong_argument_invalidates_the_folder_the_run_would_have_used(
    tmp_path, monkeypatch, capsys, arguments, folder
):
    monkeypatch.chdir(tmp_path)
    out = _old_results(tmp_path / folder)
    monkeypatch.setattr(sys, "argv", ["bench", *arguments, "--token", "s3cret", "--tokn", "s3cret"])

    assert runner.main() == 2

    assert sorted(p.name for p in out.iterdir()) == ["summary.json"]
    summary = (out / "summary.json").read_text()
    assert (json.loads(summary)["status"], json.loads(summary)["valid"]) == ("invalid", False)
    assert "s3cret" not in summary
    assert "usage:" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("arguments", "code"),
    [(["--out-dir", "given", "--help"], 0), (["--limit", "x", "--bench"], 2), (["--limit", "x", "--out-dir"], 2)],
)
def test_help_or_an_unknown_folder_changes_no_results(tmp_path, monkeypatch, arguments, code):
    monkeypatch.chdir(tmp_path)
    folders = [_old_results(tmp_path / name) for name in ("given", "artifacts/benchmarks/sample")]
    monkeypatch.setattr(sys, "argv", ["bench", *arguments])

    try:
        result = runner.main()
    except SystemExit as exc:
        result = exc.code

    assert result == code
    assert all(json.loads((folder / "summary.json").read_text())["valid"] for folder in folders)
    assert all((folder / "results.jsonl").exists() for folder in folders)


@pytest.mark.parametrize("response", [httpx.Response(401), httpx.Response(200, text="x"), httpx.Response(200, json={})])
def test_failed_login_replaces_the_old_results(start, monkeypatch, response):
    async def send(_transport: Any, _request: httpx.Request) -> httpx.Response:
        return response

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", send)

    assert [e["code"] for e in start("--email", "you@example.com")["errors"]] == ["auth_failed"]
