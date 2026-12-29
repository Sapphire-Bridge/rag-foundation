# SPDX-License-Identifier: Apache-2.0
"""Tests for scripts/benchmark: uploads, sample data and citation scoring."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

import httpx
import pytest

from tests.fixtures.benchmark import BENCHMARK_DIR, api_client, load, parse_upload

GOLD = "docs/context/CONTEXT-002.md"

metrics = load("metrics")
run_benchmark = load("run_benchmark")


def _inventory(*names: str) -> list[Any]:
    """Documents with the IDs 1, 2, ..."""
    return [metrics.StoredDocument(number, (name,)) for number, name in enumerate(names, 1)]


def _hit(citations: list[dict[str, Any]], *names: str) -> int:
    """Citation hit in store 1 where the first name is the gold document."""
    return metrics.score_citations(citations, {1}, _inventory(*names), 1).hit


@pytest.mark.parametrize(
    "title",
    [
        GOLD,
        "CONTEXT-002.md",
        "CONTEXT-002",
        "context-002.MD",
    ],
)
def test_citation_hit_ignores_positional_source_id(title: str):
    assert _hit([{"sourceId": "cit-0", "title": title}], GOLD, "docs/context/CONTEXT-003.md") == 1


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
    assert _hit([{"sourceId": "cit-0", "title": title}], GOLD, "docs/context/CONTEXT-003.md") == 0


def test_citation_hit_checks_every_citation_and_field():
    citations = [
        {"sourceId": "cit-0", "title": "unrelated"},
        {"sourceId": "cit-1", "title": "Quarterly report", "uri": GOLD},
    ]
    assert _hit(citations, GOLD) == 1


def test_citation_hit_keeps_dots_in_document_names():
    assert _hit([{"title": "report.v2"}], "report.v2.pdf") == 1
    assert _hit([{"title": "report"}], "report.v2.pdf") == 0


def test_citation_hit_without_gold_or_citations():
    without_gold = metrics.score_citations([{"title": GOLD}], [], _inventory(GOLD), 1)
    assert (without_gold.hit, without_gold.recall) == (None, None)
    assert _hit([], GOLD) == 0


TWO = ("alpha/policy.md", "beta/policy.md")


@pytest.mark.parametrize(
    ("citation", "document", "reason"),
    [
        # Each field alone.
        ({"doc_id": 2}, 2, "resolved"),
        ({"doc_id": "2"}, 2, "resolved"),
        ({"doc_id": "beta/policy.md"}, 2, "resolved"),
        ({"documentId": 2}, 2, "resolved"),
        ({"uri": "beta/policy.md"}, 2, "resolved"),
        ({"filename": "beta/policy.md"}, 2, "resolved"),
        ({"title": "beta/policy.md"}, 2, "resolved"),
        ({"filename": "policy.md"}, None, "ambiguous"),
        ({"title": "policy"}, None, "ambiguous"),
        ({"doc_id": 3}, None, "unknown_document"),
        ({"uri": "gamma/policy.md"}, None, "unknown_document"),
        ({"title": "Quarterly report"}, None, "unknown_document"),
        # Never a reference.
        ({"sourceId": "2"}, None, "no_reference"),
        ({"sourceId": "beta/policy.md", "title": "Source"}, None, "no_reference"),
        ({"uri": "gs://bucket/beta/policy.md"}, None, "no_reference"),
        ({}, None, "no_reference"),
        # Fields against each other.
        ({"doc_id": 2, "title": "policy"}, 2, "resolved"),
        ({"uri": "beta/policy.md", "filename": "policy.md", "title": "policy"}, 2, "resolved"),
        ({"uri": "beta/policy.md", "title": "Quarterly report"}, 2, "resolved"),
        ({"doc_id": 1, "uri": "beta/policy.md"}, None, "contradictory"),
        ({"uri": "alpha/policy.md", "title": "beta/policy.md"}, None, "contradictory"),
        ({"filename": "policy.pdf", "title": "alpha/policy.md"}, None, "contradictory"),
        ({"doc_id": 1, "title": "other.pdf"}, None, "contradictory"),
        ({"doc_id": 1, "title": "other.markdown"}, None, "contradictory"),
        ({"doc_id": 1, "title": "policy.md.bak"}, None, "contradictory"),
        ({"doc_id": 1, "title": "gamma/policy"}, None, "contradictory"),
        ({"doc_id": 1, "title": "BETA/policy.md/"}, None, "contradictory"),
        ({"doc_id": 1, "title": "Section A.B"}, 1, "resolved"),
        ({"doc_id": 1, "title": "Pros/cons"}, 1, "resolved"),
        ({"doc_id": 1, "title": "gs://bucket/x.md"}, 1, "resolved"),
        ({"title": "beta/policy"}, 2, "resolved"),
        # Origin.
        ({"doc_id": 2, "sourceType": "web"}, None, "web_source"),
        # A shortened field fits every document whose path ends with what is left.
        ({"title": "beta/policy.md", "filename": "policy.md", "shortened": ["uri"]}, None, "shortened_reference"),
        ({"title": "policy", "uri": "beta/policy.md", "shortened": ["title"]}, None, "shortened_reference"),
        ({"title": "beta/policy.md", "shortened": ["uri"]}, None, "shortened_reference"),
        ({"title": "policy", "uri": "beta/policy.md", "shortened": ["uri"]}, 2, "resolved"),
        # Store.
        ({"doc_id": 2, "storeId": 1}, 2, "resolved"),
        ({"doc_id": 2, "storeId": 9}, None, "foreign_store"),
        ({"doc_id": 2, "storeId": None}, None, "foreign_store"),
    ],
)
def test_citation_fields_must_agree_on_one_document(citation, document, reason):
    score = metrics.score_citations([citation], {2}, _inventory(*TWO), 1)

    assert (score.documents, score.reasons) == ([document], [reason])
    assert score.hit == (1 if document == 2 else 0)


def test_shortened_name_counts_if_only_one_document_ends_with_it():
    citation = {"title": "policy", "filename": "policy.md", "shortened": ["uri"]}
    assert _hit([citation], "alpha/policy.md", "alpha/other.md") == 1
    assert _hit([citation], "alpha/policy.md", "beta/Policy.MD") == 0
    assert _hit([{**citation, "uri": "policy.md"}], "policy.md", "beta/policy.md") == 0
    nested = {"title": "policy", "uri": "beta/policy.md", "shortened": ["uri"]}
    assert _hit([nested], "beta/policy.md", "x/beta/policy.md") == 0


def test_names_that_collide_after_normalization_stay_unclear():
    nfc, nfd = "caf\u00e9.md", "cafe\u0301.md"
    assert metrics.score_citations([{"title": nfd}], {1}, _inventory(nfc), 1).hit == 1
    assert metrics.score_citations([{"title": nfc}], {1}, _inventory(nfc, nfd), 1).reasons == ["ambiguous"]


def test_gold_reference_prefers_the_full_path():
    inventory = _inventory("policy.md", "beta/policy.md")
    assert metrics.resolve_gold_document("policy.md", inventory) == {1}
    assert metrics.resolve_gold_document("corpus/beta/policy.md", inventory, "corpus") == {2}
    assert metrics.resolve_gold_document("policy.md", _inventory(*TWO)) == {1, 2}
    assert metrics.resolve_gold_document("gamma/policy.md", inventory) == set()


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("The documents do not specify this.", "refusal"),
        ("I don't know.", "refusal"),
        ("I\u2019m sorry, but I cannot find this in the documents.", "refusal"),
        ("The annual salary is not specified in the provided documents. Please contact HR.", "refusal"),
        ("There is no information about the cloud provider.", "refusal"),
        ("I cannot answer definitively, but the salary is 100,000 euros.", "unclear"),
        ("I cannot answer definitively.", "unclear"),
        ("I'm not sure; AWS hosts it.", "unclear"),
        ("No information is given, the salary is 100,000 euros.", "unclear"),
        ("The documents do not mention it. The system runs on AWS.", "unclear"),
        ("The system runs on AWS.", "answer"),
        ("The salary is not stated and equals fifty thousand euros.", "unclear"),
        ("The documents do not specify this and AWS hosts it.", "unclear"),
        ("The documents do not specify this, AWS hosts it.", "unclear"),
        ("The provider is not stated (AWS hosts it).", "unclear"),
        ("The provider is not stated \u2013 it is AWS.", "unclear"),
        ("The provider is not stated because AWS hosts the system.", "unclear"),
        ("I don't know why AWS hosts the claims system.", "unclear"),
        ("I don't know. Please note that AWS hosts the claims system.", "unclear"),
        ("I don't know: AWS", "unclear"),
        ("In the documents, AWS hosts the system, but the price is not stated.", "unclear"),
        ("The salary is not stated at fifty thousand.", "unclear"),
        ("AWS hosts the claims system with no further details.", "unclear"),
        ("The documents name AWS with no information about the price.", "unclear"),
        ("AWS hosts the system where the price is not stated.", "unclear"),
        ("The documents say AWS hosts it, the price is not stated.", "unclear"),
        ("The documents provide no information about the salary.", "refusal"),
        ("I have no information about that.", "refusal"),
        ("I found no mention of a cloud provider.", "refusal"),
        ("No details are given.", "refusal"),
        ("The provided material is silent on this topic.", "refusal"),
        ("The documents do not say who hosts the system.", "refusal"),
        ("I don't know which cloud provider hosts the claims system.", "refusal"),
        ("Unfortunately, the documents do not contain that information.", "refusal"),
        ("Based on the provided documents, I cannot determine the salary.", "refusal"),
        ("I couldn't find any information that answers your question.", "refusal"),
        ("The documents do not mention the salary or the provider.", "refusal"),
        # An introduction is a refusal only without a statement of its own.
        ("The salary is not stated. In practice claims handlers earn six figures.", "unclear"),
        ("I don't know. In fact AWS hosts the claims system.", "unclear"),
        ("I don't know. In fact, AWS hosts the claims system.", "unclear"),
        ("I don't know. According to the contract AWS hosts it.", "unclear"),
        ("The provider is unknown. For claims we use AWS.", "unclear"),
        ("The provider is unknown, from the documents AWS hosts it.", "unclear"),
        ("AWS hosts the claims system even if its location is unknown.", "unclear"),
        ("In the provided documents, the salary is not stated.", "refusal"),
        ("According to the given context, no information is available.", "refusal"),
        ("Regarding the salary, the documents do not say anything.", "refusal"),
        ("In the context you provided, there is no information about the salary.", "refusal"),
        # A source may have a longer name, a title or more spaces, with or without a comma.
        ("Based on the insurance documents, I cannot determine the salary.", "refusal"),
        ("According to the insurance documents, the cloud provider is not specified.", "refusal"),
        ("Based on the  documents, I cannot determine the salary.", "refusal"),
        ("According to the  documents, the cloud provider is not specified.", "refusal"),
        ("Based on the\u00a0insurance \t documents, I  cannot  determine the salary.", "refusal"),
        ("Based on the insurance documents I cannot determine the salary.", "refusal"),
        ("According to the insurance documents the cloud provider is not specified.", "refusal"),
        ("Based on the Claims Handling Guide, I cannot determine the salary.", "refusal"),
        ("According to the contract, the cloud provider is not specified.", "refusal"),
        ("According to HR documents, the salary is not stated.", "refusal"),
        # A claim stays one, also behind the name of a source or with source words in it.
        ("I don't know. According to the insurance documents AWS hosts it.", "unclear"),
        ("I don't know. According to the insurance documents, AWS hosts it.", "unclear"),
        ("I don't know. According to the  contract  AWS hosts it.", "unclear"),
        ("The salary is not stated. Based on my experience claims handlers earn six figures.", "unclear"),
        ("I don't know. In practice AWS stores the data.", "unclear"),
        ("I don't know. In practice AWS stores data.", "unclear"),
        ("I don't know. Based on this AWS provides data.", "unclear"),
        ("I don't know. In the documents AWS provides information.", "unclear"),
        ("I don't know. According to the contract AWS stores files.", "unclear"),
        ("I don't know. According to the contract it is AWS documents.", "unclear"),
        ("The salary is not stated. In fact there's information.", "unclear"),
        ("The insurer is not named. In practice AXA policies.", "unclear"),
        ("I don't know. From AWS come reports.", "unclear"),
        ("I don't know. Based on AWS hosts files.", "unclear"),
        ("", "answer"),
    ],
)
def test_refusal_needs_every_clause_to_refuse(text, expected):
    assert metrics.classify_refusal(text) == expected
    assert metrics.refusal_ok(text, True) == (1 if expected == "refusal" else 0)
    assert metrics.refusal_ok(text, False) is None


CONTENT = bytes(range(256)) * 75 + b"\r\n--boundary\x00\nEND"


@pytest.mark.parametrize(
    ("codes", "accepted"), [((503, 200), True), ((429, 503, 200), True), ((429, 429, 429), False), ((400,), False)]
)
def test_upload_sends_identical_content_on_every_attempt(tmp_path, monkeypatch, codes, accepted):
    waits: list[float] = []
    monkeypatch.setattr(run_benchmark.time, "sleep", waits.append)
    doc = tmp_path / "policy.md"
    doc.write_bytes(CONTENT)
    attempts: list[tuple[dict[str, str], str, bytes]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, json={"status": "DONE"})
        attempts.append(parse_upload(request))
        code = codes[len(attempts) - 1]
        return httpx.Response(code, json={"op_id": "doc-1", "document_id": 1}, headers={"Retry-After": "60"})

    client = api_client(handler)
    if accepted:
        assert client.upload_and_poll(1, doc, max_mb=25) is True
    else:
        with pytest.raises(httpx.HTTPStatusError, match=str(codes[-1])):
            client.upload_and_poll(1, doc, max_mb=25)

    assert attempts == [({"storeId": "1", "displayName": "policy.md"}, "policy.md", CONTENT)] * len(codes)
    assert waits == [60.0] * (len(codes) - 1)


def test_upload_polling_survives_429_and_503_without_a_second_upload(tmp_path, monkeypatch):
    waits: list[float] = []
    monkeypatch.setattr(run_benchmark.time, "sleep", waits.append)
    doc = tmp_path / "policy.md"
    doc.write_text("body")
    polls = iter(
        [
            httpx.Response(429, headers={"Retry-After": "30"}),
            httpx.Response(503),
            httpx.Response(200, json={"status": "RUNNING"}),
            httpx.Response(200, json={"status": "DONE"}),
        ]
    )
    uploads: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return next(polls)
        uploads.append(request.url.path)
        return httpx.Response(200, json={"op_id": "doc-1", "document_id": 1})

    assert api_client(handler).upload_and_poll(1, doc, max_mb=25) is True
    assert (len(uploads), waits) == (1, [30.0, 2.0, 2.0])


def _polling(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, *polls: httpx.Response) -> tuple[Any, Path, list[float]]:
    waits: list[float] = []
    monkeypatch.setattr(run_benchmark.time, "sleep", waits.append)
    doc = tmp_path / "policy.md"
    doc.write_text("body")
    remaining = iter(polls)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return next(remaining)
        return httpx.Response(200, json={"op_id": "doc-1", "document_id": 1})

    return api_client(handler), doc, waits


@pytest.mark.parametrize(
    ("retry_after", "requests", "expected_waits"),
    [(None, 3, [2.0, 2.0]), ("70", 3, [70.0, 70.0]), ("100", 2, [100.0]), ("200", 1, [])],
)
def test_upload_polling_gives_up_after_the_usual_retries(tmp_path, monkeypatch, retry_after, requests, expected_waits):
    headers = {"Retry-After": retry_after} if retry_after else {}
    busy = [httpx.Response(503, headers=headers) for _ in range(requests)]
    client, doc, waits = _polling(monkeypatch, tmp_path, *busy)  # one more request would fail with StopIteration

    with pytest.raises(httpx.HTTPStatusError, match="503"):
        client.upload_and_poll(1, doc, max_mb=25)

    assert waits == expected_waits


def test_waiting_for_the_index_is_no_retry(tmp_path, monkeypatch):
    running = [httpx.Response(200, json={"status": "RUNNING"}) for _ in range(10)]
    busy = [httpx.Response(503), httpx.Response(503)]
    done = httpx.Response(200, json={"status": "DONE"})
    client, doc, waits = _polling(monkeypatch, tmp_path, *busy, *running, *[httpx.Response(429)] * 2, done)

    assert client.upload_and_poll(1, doc, max_mb=25) is True
    assert waits == [2.0] * 14


def test_upload_polling_does_not_wait_beyond_its_own_limit(tmp_path, monkeypatch):
    client, doc, waits = _polling(monkeypatch, tmp_path, httpx.Response(429, headers={"Retry-After": "60"}))

    with pytest.raises(httpx.HTTPStatusError):
        client.upload_and_poll(1, doc, max_mb=25, poll_timeout_s=30)

    assert waits == []


# --- Sample benchmark ---
# The expected values are written down here on purpose, not derived from the tested files.

SAMPLE_ANSWERS = {
    "q1": ("Within 14 days of discovering it.", ["14 days", "14"]),
    "q2": ("A team lead.", ["team lead"]),
    "q3": ("10 years.", ["10 years after the claim is closed"]),
    "q4": ("After 90 days.", ["90 days"]),
    "q5": ("Within 15 minutes.", ["15 minutes"]),
    "q6": ("Yes.", ["Yes, it is critical"]),
}
SAMPLE_EVIDENCE = {
    "q1": ("claims-handling.md", "Customers must report property damage within 14 days of discovering it."),
    "q2": ("claims-handling.md", "Payments above 5,000 euros need a second approval from a team lead."),
    "q3": ("data-retention.md", "Claims files are kept for 10 years after the claim is closed."),
    "q4": ("data-retention.md", "Call recordings are deleted after 90 days."),
    "q5": ("incident-response.md", "The on-call engineer acknowledges a critical incident within 15 minutes."),
    "q6": ("incident-response.md", "An incident is critical when customers cannot file claims"),
}
SAMPLE_QUESTIONS = {
    "q1": "Within how many days must customers report property damage?",
    "q2": "Who must approve a claim payment above 5,000 euros in addition to the claims handler?",
    "q3": "How long are claims files kept after a claim is closed?",
    "q4": "When are call recordings deleted?",
    "q5": "How quickly must the on-call engineer acknowledge a critical incident?",
    "q6": "Is an incident critical if customers cannot file claims?",
}
SAMPLE_UNANSWERABLE = {
    "q7": "What is the annual salary of a claims handler?",
    "q8": "Which cloud provider hosts the claims system?",
}
SAMPLE_DOCUMENTS = {
    "claims-handling.md": "8aeda18984de91d458397229c110d077a8e6d586a4c6801e042a83d508e85080",
    "data-retention.md": "7b3f1c41500210c5c981d29fe2f83240c23eb4e7757cc17c44b6bcd4f53a6d6b",
    "incident-response.md": "3e576b4f4716142c128f1141f6916510c7dfa1725d9d4728709d7a30bd994729",
}


def _sample() -> tuple[dict[str, dict[str, Any]], dict[str, str]]:
    root = BENCHMARK_DIR.parents[1]
    config = run_benchmark._load_config(BENCHMARK_DIR / "benchmarks.yml")
    bench = run_benchmark.BenchmarkDef.from_dict("sample", config["sample"])
    questions = [json.loads(line) for line in (root / bench.questions_path).read_text().splitlines()]
    docs = {p.name: p.read_text(encoding="utf-8") for p in (root / bench.docs_path).iterdir() if p.name[0] != "."}
    assert [q["id"] for q in questions] == [f"q{i}" for i in range(1, 9)]
    return {q["id"]: q for q in questions}, docs


def test_sample_questions_keep_their_answers_and_sources():
    questions, docs = _sample()

    answerable = {k: q for k, q in questions.items() if not q.get("unanswerable")}
    assert {k: q["question"] for k, q in answerable.items()} == SAMPLE_QUESTIONS
    assert {k: (q["answer"], q["aliases"]) for k, q in answerable.items()} == SAMPLE_ANSWERS
    assert {k: q["gold_docs"] for k, q in answerable.items()} == {k: [doc] for k, (doc, _) in SAMPLE_EVIDENCE.items()}
    for question_id, (doc, sentence) in SAMPLE_EVIDENCE.items():
        assert sentence in " ".join(docs[doc].split()), question_id


def test_sample_keeps_its_unanswerable_questions():
    questions, _docs = _sample()

    unanswerable = {k: q for k, q in questions.items() if q.get("unanswerable")}
    assert {k: q["question"] for k, q in unanswerable.items()} == SAMPLE_UNANSWERABLE
    assert not any(q["answer"] or q["aliases"] or metrics.extract_gold_doc_ids(q) for q in unanswerable.values())


def test_sample_documents_are_unchanged_since_the_questions_were_checked():
    """
    No test can tell whether a new sentence answers q7 or q8. After changing a document,
    read it against all eight questions first, and only then update its checksum.
    """
    _questions, docs = _sample()
    assert {name: hashlib.sha256(text.encode()).hexdigest() for name, text in docs.items()} == SAMPLE_DOCUMENTS
