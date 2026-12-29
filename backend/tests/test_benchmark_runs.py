# SPDX-License-Identifier: Apache-2.0
"""Whole benchmark runs against an in-memory backend: result rows, summary and exit code."""

from __future__ import annotations

import json
import sys
import threading
import unicodedata
from pathlib import Path
from typing import Any

import httpx
import pytest

from tests.fixtures.benchmark import BENCHMARK_DIR, DONE, FINISH, Bench, FakeBackend, answer, delta, load

runner = load("run_benchmark")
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
    backend.reply = lambda _q, _s: answer("14", source, stores=backend.store_map())
    bench = Bench(tmp_path, [_question(gold_docs=[gold])], {name: name for name in files})

    summary = bench.run(backend)

    assert (bench.rows()[0]["citation_hit"], summary["citation_hit_rate"]) == (hit, hit)
    assert summary["error_rate"] == 0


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


def test_marker_without_proof_is_not_trusted(tmp_path):
    bench = Bench(tmp_path, [_question()], THREE_DOCS)
    (bench.docs / ".uploads.bench.done").write_text("ok")
    empty = FakeBackend()
    summary = bench.run(empty)
    assert len(empty.uploads) == 3
    assert summary["status"] == "completed"

    (bench.docs / ".uploads.bench.done").write_text("ok")
    _assert_invalid(bench, bench.run(empty), *["unverified_document"] * 3)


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
    if "14" in body.split(FINISH)[0]:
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


def test_exit_code_tells_complete_faulty_and_invalid_runs_apart():
    assert runner.exit_code({"valid": True, "error_count": 0}) == 0
    assert runner.exit_code({"valid": True, "error_count": 1}) == 1
    assert runner.exit_code({"valid": False}) == 2


def test_stream_that_never_ends_is_cut_off_after_the_timeout(monkeypatch):
    now = iter(range(0, 1000, 10))
    monkeypatch.setattr(runner.time, "monotonic", lambda: next(now))
    endless = (line for _ in iter(int, 1) for line in (delta("x").strip(), ""))

    result = runner._read_chat_stream(endless, deadline=60)

    assert (result.status, result.text) == ("timeout", "xxxx")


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


def test_command_line_reports_invalid_start_and_clears_old_results(tmp_path, monkeypatch):
    out = tmp_path / "out"
    out.mkdir()
    (out / "results.jsonl").write_text("{}\n")
    (out / "summary.json").write_text('{"em": 1.0}')
    monkeypatch.setattr(runner.httpx, "post", lambda *_a, **_k: httpx.Response(401, request=httpx.Request("POST", "/")))
    config = str(BENCHMARK_DIR / "benchmarks.yml")
    monkeypatch.setattr(sys, "argv", ["bench", "--config", config, "--email", "you@example.com", "--out-dir", str(out)])

    assert runner.main() == 2

    summary = json.loads((out / "summary.json").read_text())
    assert (summary["valid"], summary["errors"][0]["code"]) == (False, "auth_failed")
    assert not {"em"} & set(summary)
    assert not (out / "results.jsonl").exists()
