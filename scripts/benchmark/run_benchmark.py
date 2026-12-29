"""
Standalone benchmark runner that reuses the existing backend API:
- Auth via /api/auth/token (dev) or /api/auth/login (email+password) or pass --token
- Find or create the stores, upload missing docs and check that each store holds exactly the expected files
- Run questions from a JSONL file through /api/chat (SSE), capture answers + citations
- Compute EM/F1/refusal/citation-hit and write JSONL/CSV + summary

Exit codes: 0 all rows ok, 1 completed with row errors, 2 no valid quality result.
"""

from __future__ import annotations

import argparse
import asyncio
import concurrent.futures
import csv
import datetime
import difflib
import json
import math
import re
import sys
import time
import uuid
from collections import Counter
from dataclasses import dataclass, field
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any, AsyncIterable, AsyncIterator, Collection, Coroutine, Iterable, NoReturn, Optional, TypeVar

import httpx

from .metrics import (
    classify_refusal,
    em_f1,
    extract_gold_doc_ids,
    mean,
    p95,
    refusal_ok,
    resolve_gold_document,
    score_citations,
)
from .stores import InvalidRun, PreparedStore, check_files_unchanged, check_unchanged, prepare_store, run_error

DEFAULT_BASE_URL = "http://localhost:8000/api"
DEFAULT_BENCH = "sample"
DEFAULT_TIMEOUT_S = 60.0
DEFAULT_RETRY_BUDGET_S = 150.0  # two waits of a full rate-limit window
MAX_ATTEMPTS = 3
RETRY_STATUS_CODES = frozenset({429, 500, 502, 503})
POLL_INTERVAL_S = 2.0
CLOSE_TIMEOUT_S = 1.0  # for closing a connection whose answer is already known
# Options of older configs that the chat API does not know.
IGNORED_OPTIONS = ("top_k", "language")
_T = TypeVar("_T")
CITATION_FIELDS = tuple(
    "title snippet sourceId doc_id documentId uri filename storeId sourceType titleReplaced".split()
)
CSV_FIELDS = (
    "run_id bench id content_verified question domain difficulty context_doc expected_behavior pred_answer "
    "gold_answer unanswerable em f1 refusal_ok refusal_class citation_hit document_recall latency_ms "
    "total_ms wait_ms attempts status model_requested model"
).split()


def _load_config(path: Path) -> dict[str, Any]:
    try:
        import yaml  # type: ignore
    except ImportError as exc:  # pragma: no cover - optional dep
        raise SystemExit("pyyaml is required to read benchmarks.yml (pip install pyyaml)") from exc
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, yaml.YAMLError) as exc:
        raise InvalidRun([run_error("invalid_config", f"Cannot read {path}: {exc}")]) from exc
    if not isinstance(data, dict):
        raise InvalidRun([run_error("invalid_config", f"{path} holds no benchmarks")])
    return data


def _read_jsonl(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


def _docs_path(value: Any, key: str) -> Optional[Path]:
    """A configured folder, or None if it is not set. An empty text is not the current folder."""
    if value is not None and not isinstance(value, str):
        raise InvalidRun([run_error("invalid_config", f"{key} must be a path, not {value!r}")])
    return Path(value) if value and value.strip() else None


@dataclass
class BenchmarkDef:
    name: str
    display_name: str
    store_id: Optional[int]
    skip_upload: bool
    questions_path: Path
    docs_path: Optional[Path]
    docs_path_per_store: dict[str, Optional[Path]]
    concurrency: int
    max_questions: Optional[int]
    model: Optional[str] = None
    description: Optional[str] = None
    ignored_options: list[str] = field(default_factory=list)

    @classmethod
    def from_dict(cls, name: str, data: dict[str, Any]) -> "BenchmarkDef":
        if not isinstance(data, dict) or not isinstance(data.get("questions"), str) or not data["questions"].strip():
            raise InvalidRun([run_error("invalid_config", f"Benchmark {name} needs a questions file")])
        side_paths = data.get("docs_path_per_store") or {}
        if not isinstance(side_paths, dict):
            raise InvalidRun([run_error("invalid_config", "docs_path_per_store must map store names to paths")])
        if len({str(key) for key in side_paths}) < len(side_paths):  # YAML tells 1 from "1"
            raise InvalidRun([run_error("invalid_config", "docs_path_per_store names a store twice")])
        max_questions = data.get("max_questions")
        if max_questions is not None and not isinstance(max_questions, int):
            message = f"max_questions must be a whole number, not {max_questions!r}"
            raise InvalidRun([run_error("invalid_config", message)])
        display = data.get("display_name") or data.get("store") or name
        return cls(
            name=name,
            display_name=display,
            store_id=data.get("store_id"),
            skip_upload=bool(data.get("skip_upload", False)),
            questions_path=Path(data["questions"]),
            docs_path=_docs_path(data.get("docs_path"), "docs_path"),
            docs_path_per_store={str(k): _docs_path(v, f"docs_path_per_store.{k}") for k, v in side_paths.items()},
            concurrency=int(data.get("concurrency", 3)),
            max_questions=max_questions,
            model=data.get("model"),
            description=data.get("description"),
            ignored_options=[key for key in IGNORED_OPTIONS if key in data],
        )


def _retry_after_s(resp: httpx.Response) -> Optional[float]:
    """Seconds from a Retry-After header, which holds a number or a date."""
    value = resp.headers.get("Retry-After", "").strip()
    if value.isdecimal():
        return float(value)
    try:
        when = parsedate_to_datetime(value)
    except (TypeError, ValueError):
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=datetime.timezone.utc)
    return max(0.0, (when - datetime.datetime.now(datetime.timezone.utc)).total_seconds())


class _Retry:
    """Bounded retries of one request: at most MAX_ATTEMPTS and at most `budget_s` of waiting."""

    def __init__(self, budget_s: float) -> None:
        self.attempts = 1
        self.waited_s = 0.0
        self._budget_s = budget_s

    def wait(self, resp: httpx.Response, fixed_delay_s: Optional[float] = None, deadline: float = math.inf) -> bool:
        """
        Wait before the next attempt, or return False if this response is final.

        Without Retry-After the waits grow, unless `fixed_delay_s` is given, which is
        then also the shortest wait. No wait goes beyond `deadline` (monotonic time).
        """
        if resp.status_code not in RETRY_STATUS_CODES or self.attempts >= MAX_ATTEMPTS:
            return False
        retry_after = _retry_after_s(resp)
        if fixed_delay_s is not None:
            delay = max(fixed_delay_s, retry_after or 0.0)
        else:
            delay = 2.0**self.attempts if retry_after is None else retry_after
        if self.waited_s + delay > self._budget_s or time.monotonic() + delay > deadline:
            return False
        time.sleep(delay)
        self.waited_s += delay
        self.attempts += 1
        return True


@dataclass
class ChatAnswer:
    """Outcome of one question. Only status "ok" is a complete answer; otherwise `text` is for diagnosis."""

    text: str
    citations: list[dict[str, Any]]
    status: str
    model: Optional[str] = None  # the model the backend reports in the finish frame
    latency_ms: float = 0.0  # last attempt only
    total_ms: float = 0.0  # all attempts and waits
    wait_ms: float = 0.0
    attempts: int = 1


async def _sse_events(lines: AsyncIterable[str]) -> AsyncIterator[str]:
    """
    The data of each event. Its `data` lines belong together and a blank line ends it.

    An event without that blank line is cut off and therefore not reported.
    """
    data: list[str] = []
    async for line in lines:
        if not line:
            if data:
                yield "\n".join(data)
            data = []
        elif line == "data" or line.startswith("data:"):
            data.append(line[len("data:") :].removeprefix(" "))


def _is_valid_event(payload: Any) -> bool:
    if not isinstance(payload, dict) or not isinstance(payload.get("type"), str):
        return False
    if payload["type"] == "text-delta":
        return isinstance(payload.get("delta"), str)
    if payload["type"] == "source-document":
        return isinstance(payload.get("shortened", []), list) and not any(
            isinstance(payload.get(key), (dict, list)) for key in CITATION_FIELDS
        )
    return True


async def _read_chat_stream(lines: AsyncIterable[str], answer: ChatAnswer) -> None:
    """
    Read one SSE answer into `answer`. It is complete only with `finish` followed by `[DONE]`.

    The first problem decides the status. Text and citations are stored as they arrive,
    so they are kept if reading is interrupted.
    """
    finished = False
    answer.status = "incomplete_stream"
    async for data in _sse_events(lines):
        if data.strip() == "[DONE]":
            if finished:
                answer.status = "ok"
            return
        try:
            payload = json.loads(data)
        except ValueError:
            payload = None
        if not _is_valid_event(payload):
            answer.status = "sse_parse_error"
            return
        ptype = payload["type"]
        if ptype == "error":
            answer.status = f"sse_error_{payload.get('code') or payload.get('errorText') or 'unknown'}"
            return
        if finished:
            answer.status = "sse_order_error"
            return
        if ptype == "text-delta":
            answer.text += payload["delta"]
        elif ptype == "source-document":
            answer.citations.append({key: payload[key] for key in (*CITATION_FIELDS, "shortened") if key in payload})
        elif ptype == "finish":
            if payload.get("finishReason") != "stop":
                answer.status = f"finish_{payload.get('finishReason')}"
                return
            finished = True
            usage = payload.get("usage")
            answer.model = usage.get("model") if isinstance(usage, dict) else None


def _run_without_lingering(attempt: Coroutine[Any, Any, _T]) -> _T:
    """Like `asyncio.run`, which would also wait for helper threads, such as a name lookup that hangs."""
    loop = asyncio.new_event_loop()
    try:
        result = loop.run_until_complete(attempt)
        loop.run_until_complete(loop.shutdown_asyncgens())
        return result
    finally:
        loop.close()


class ApiClient:
    def __init__(
        self,
        base_url: str,
        token: str,
        timeout: float = DEFAULT_TIMEOUT_S,
        retry_budget_s: float = DEFAULT_RETRY_BUDGET_S,
    ):
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self.retry_budget_s = retry_budget_s
        self.chat_transport: Optional[httpx.AsyncBaseTransport] = None  # None: a real connection
        self.session = httpx.Client(
            timeout=timeout,
            headers={
                "Authorization": f"Bearer {token}",
                "X-Requested-With": "XMLHttpRequest",  # required by backend middleware
            },
        )

    @classmethod
    def from_credentials(
        cls,
        base_url: str,
        email: str,
        password: Optional[str],
        timeout: float = DEFAULT_TIMEOUT_S,
        **options: Any,
    ) -> "ApiClient":
        """Log in, in at most `timeout` seconds from connecting to the last byte."""
        path, body = ("login", {"email": email, "password": password}) if password else ("token", {"email": email})

        async def log_in() -> httpx.Response:
            async with (
                asyncio.timeout(timeout),
                httpx.AsyncClient(headers={"X-Requested-With": "XMLHttpRequest"}, timeout=timeout) as session,
            ):
                return await session.post(f"{base_url.rstrip('/')}/auth/{path}", json=body)

        try:
            resp = _run_without_lingering(log_in())
        except TimeoutError as exc:
            raise httpx.ReadTimeout(f"Login took longer than {timeout} s") from exc
        resp.raise_for_status()
        try:
            token = resp.json()["access_token"]
        except (ValueError, KeyError, TypeError):
            token = None
        if not token or not isinstance(token, str):
            raise InvalidRun([run_error("auth_failed", "The login response holds no access token")])
        return cls(base_url, token, timeout=timeout, **options)

    def _request(self, method: str, path: str, **kwargs: Any) -> Any:
        retry = _Retry(self.retry_budget_s)
        while True:
            resp = self.session.request(method, f"{self.base_url}{path}", **kwargs)
            if not retry.wait(resp):
                resp.raise_for_status()
                return resp.json()

    def list_documents(self, store_id: int) -> list[dict[str, Any]]:
        return self._request("GET", f"/documents/store/{store_id}")

    def list_stores(self) -> list[dict[str, Any]]:
        return self._request("GET", "/stores")

    def find_store(self, display_name: str, store_id: Optional[int] = None, create: bool = True) -> dict[str, Any]:
        """Return the store row, which is created if there is none and `create` allows it."""
        for row in self.list_stores():
            if row["id"] == store_id if store_id else row.get("display_name") == display_name:
                return row
        if store_id or not create:
            wanted = f"ID {store_id}" if store_id else display_name
            raise InvalidRun([run_error("store_missing", f"Store {wanted} does not exist for this user")])
        return self._request("POST", "/stores", json={"display_name": display_name})

    def upload_and_poll(
        self,
        store_id: int,
        file_path: Path,
        max_mb: int,
        poll_timeout_s: float = 300,
        *,
        display_name: Optional[str] = None,
    ) -> bool:
        """
        Upload a file and wait until it is indexed, at most `poll_timeout_s` seconds.

        Asking again after an HTTP error is a retry, with the same limits as everywhere.
        Asking again while the backend is still indexing is not.
        """
        # Best-effort MIME guess; backend allow-list must permit it.
        mime = "application/pdf" if file_path.suffix.lower() == ".pdf" else "text/plain"
        size_mb = file_path.stat().st_size / (1024 * 1024)
        if size_mb > max_mb:
            raise RuntimeError(f"File {file_path} exceeds max upload size {max_mb} MB")
        # Bytes instead of a file handle: a retry must send the full content again.
        files = {"file": (file_path.name, file_path.read_bytes(), mime)}
        data = {"storeId": str(store_id), "displayName": display_name or file_path.name}
        accepted = self._request("POST", "/upload", data=data, files=files)
        deadline = time.monotonic() + poll_timeout_s
        retry = _Retry(self.retry_budget_s)
        while True:
            resp = self.session.get(f"{self.base_url}/upload/op-status/{accepted['op_id']}")
            if not retry.wait(resp, POLL_INTERVAL_S, deadline):
                resp.raise_for_status()
                status = resp.json().get("status")
                if status in {"DONE", "ERROR"}:
                    return status == "DONE"
                retry = _Retry(self.retry_budget_s)
                if time.monotonic() + POLL_INTERVAL_S > deadline:
                    raise TimeoutError(f"Upload polling exceeded {poll_timeout_s}s for {file_path}")
                time.sleep(POLL_INTERVAL_S)

    async def _ask_once(self, body: dict[str, Any], timeout: float) -> tuple[ChatAnswer, Optional[httpx.Response]]:
        """
        One attempt, from connecting to the end of the stream, in at most `timeout` seconds.

        The limit has to interrupt the attempt from outside: an httpx timeout starts anew
        with every received block, so a slow or dripping server could exceed it at will.
        Once the outcome is known, closing the connection has its own short limit and
        cannot change it.
        """
        answer = ChatAnswer("", [], "connection_error")
        resp: Optional[httpx.Response] = None
        started = time.perf_counter()
        decided = False
        try:
            async with (
                asyncio.timeout(timeout) as limit,
                httpx.AsyncClient(
                    headers=self.session.headers, timeout=timeout, transport=self.chat_transport
                ) as session,
                session.stream(
                    "POST", f"{self.base_url}/chat", json=body, headers={"Accept": "text/event-stream"}
                ) as resp,
            ):
                if resp.is_success:
                    await _read_chat_stream(resp.aiter_lines(), answer)
                else:
                    answer.status = f"http_error_{resp.status_code}"
                decided = True
                answer.latency_ms = round((time.perf_counter() - started) * 1000, 1)
                if not limit.expired():
                    limit.reschedule(asyncio.get_running_loop().time() + CLOSE_TIMEOUT_S)
        except (TimeoutError, httpx.RequestError) as exc:
            if not decided:
                timed_out = isinstance(exc, (TimeoutError, httpx.TimeoutException))
                answer.status = "timeout" if timed_out else "connection_error"
                answer.latency_ms = round((time.perf_counter() - started) * 1000, 1)
        answer.text = answer.text.strip()
        return answer, resp

    def ask(
        self, store_id: int, question: str, timeout: Optional[float] = None, model: Optional[str] = None
    ) -> ChatAnswer:
        """
        Ask one question. `timeout` limits each whole attempt; waits between attempts do not count.

        Only an HTTP error before the stream is retried. Once a stream has begun, the
        backend may already have produced an answer, so its errors are final.
        """
        timeout = self.timeout if timeout is None else timeout
        body: dict[str, Any] = {"question": question, "storeIds": [store_id]}
        if model:
            body["model"] = model
        retry = _Retry(self.retry_budget_s)
        started = time.perf_counter()
        while True:
            answer, resp = _run_without_lingering(self._ask_once(body, timeout))
            answer.attempts = retry.attempts
            if resp is None or not answer.status.startswith("http_error_") or not retry.wait(resp):
                break
        answer.total_ms = round((time.perf_counter() - started) * 1000, 1)
        answer.wait_ms = round(retry.waited_s * 1000, 1)
        return answer


class RunOutput:
    """Result files of one run. Until the run is complete, summary.json says that it is not valid."""

    def __init__(self, out_dir: Path, bench_name: str) -> None:
        self.out_dir = out_dir
        self.head = {
            "run_id": uuid.uuid4().hex,
            "bench": bench_name,
            "started_at": datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds"),
        }
        out_dir.mkdir(parents=True, exist_ok=True)
        # First the summary: old results must at no point look like those of a valid run.
        self.write_summary({"status": "running", "valid": False})
        for name in ("results.jsonl", "results.csv"):
            (out_dir / name).unlink(missing_ok=True)

    def write_summary(self, content: dict[str, Any]) -> dict[str, Any]:
        summary = {**self.head, **content}
        (self.out_dir / "summary.json").write_text(json.dumps(summary, indent=2, ensure_ascii=False), encoding="utf-8")
        return summary

    def write_invalid(self, errors: list[dict[str, Any]]) -> dict[str, Any]:
        for error in errors:
            print(f"[invalid] {error['code']}: {error['message']}", file=sys.stderr)
        return self.write_summary({"status": "invalid", "valid": False, "errors": errors})

    def write_rows(self, rows: list[dict[str, Any]]) -> None:
        with (self.out_dir / "results.jsonl").open("w", encoding="utf-8") as f:
            for row in rows:
                f.write(json.dumps(row, ensure_ascii=False) + "\n")
        with (self.out_dir / "results.csv").open("w", newline="", encoding="utf-8") as f:
            writer = csv.DictWriter(f, fieldnames=CSV_FIELDS, extrasaction="ignore")
            writer.writeheader()
            writer.writerows(rows)


def exit_code(summary: dict[str, Any]) -> int:
    if not summary["valid"]:
        return 2
    return 1 if summary["error_count"] else 0


def _load_questions(path: Path, limit: Optional[int]) -> tuple[list[dict[str, Any]], list[Any]]:
    """The questions to run, and the `store` value of every question in the file."""
    try:
        questions = _read_jsonl(path)
    except (OSError, ValueError) as exc:
        raise InvalidRun([run_error("invalid_questions", f"Cannot read {path}: {exc}")]) from exc
    all_keys = [q["store"] for q in questions if isinstance(q, dict) and q.get("store")]
    if limit is not None:
        questions = questions[:limit]
    if not questions:
        raise InvalidRun([run_error("no_questions", f"No questions to run from {path}")])
    errors = []
    seen: set[str] = set()
    for number, record in enumerate(questions, 1):
        if not isinstance(record, dict) or not isinstance(record.get("question"), str) or not record["question"]:
            errors.append(run_error("invalid_question", f"Question {number} has no text"))
            continue
        record.setdefault("id", f"q{number}")
        if str(record["id"]) in seen:
            errors.append(run_error("duplicate_question_id", f"Question ID {record['id']} is used twice"))
        seen.add(str(record["id"]))
    if errors:
        raise InvalidRun(errors)
    return questions, all_keys


def _paths_per_store(
    client: ApiClient, bench: BenchmarkDef, keys: Iterable[Any], store_ids: Collection[int]
) -> tuple[dict[int, list[Path]], list[dict[str, Any]]]:
    """
    Every path the configuration gives for each used store, whatever name it uses there.

    `keys` are the `store` values of all questions, also of those that this run leaves out: they
    say whether "1" is a name or an ID. Otherwise it is a display name, or else an ID.
    """
    rows = client.list_stores()

    def ids(field: str, value: Any) -> list[int]:
        return [int(row["id"]) for row in rows if str(row.get(field)) == str(value)]

    def find(name: str) -> set[int]:
        if name == bench.display_name:
            return {bench.store_id} if bench.store_id else set(ids("display_name", name)[:1])
        # As in _prepare_stores: a number is an ID, a text is a display name.
        asked = [("id" if isinstance(key, int) else "display_name", key) for key in keys if str(key) == name]
        found = {store_id for field, key in asked for store_id in ids(field, key)[:1]}
        return found or set(ids("display_name", name) or ids("id", name))

    paths: dict[int, list[Path]] = {store_id: [] for store_id in store_ids}
    configured = [(bench.display_name, bench.docs_path), *bench.docs_path_per_store.items()]
    errors = []
    for name, path in configured:
        used = find(name) & paths.keys()
        if path is None or not used:
            continue
        if not path.is_dir():  # before resolving: "docs/missing/.." is not the same as "docs"
            errors.append(run_error("docs_path_missing", f"docs_path {path} is not a directory"))
        for store_id in used:
            paths[store_id].append(path)
    return paths, errors


def _prepare_stores(
    client: ApiClient,
    bench: BenchmarkDef,
    questions: list[dict[str, Any]],
    all_keys: Iterable[Any],
    upload: bool,
    max_upload_mb: int,
) -> dict[Any, PreparedStore]:
    """
    Prepare every store the questions use, once and before any question runs.

    The key is the `store` value of the question, None for the default store. Several keys
    can mean the same store. What they require is put together first, so that the result
    does not depend on the order of the questions. `all_keys` has the keys of left out questions, too.
    """
    keys = list(dict.fromkeys(q.get("store") or None for q in questions))
    store_ids: dict[Any, int] = {}
    names: dict[int, str] = {}
    errors: list[dict[str, Any]] = []
    for key in keys:
        try:
            if key is None or key == bench.display_name:
                store = client.find_store(bench.display_name, bench.store_id, create=upload)
            else:
                store = client.find_store(str(key), key if isinstance(key, int) else None, create=upload)
        except InvalidRun as exc:
            errors += exc.errors
            continue
        store_id = store_ids[key] = int(store["id"])
        names[store_id] = str(store.get("display_name") or key or bench.display_name)
    if errors:
        raise InvalidRun(errors)
    docs_paths, errors = _paths_per_store(client, bench, all_keys, set(store_ids.values()))
    if errors:
        raise InvalidRun(errors)
    for store_id, paths in docs_paths.items():
        if len({path.resolve() for path in paths}) > 1:
            listed = ", ".join(sorted({str(path) for path in paths}))
            message = f"Store {names[store_id]} is used with different docs_path values: {listed}"
            errors.append(run_error("conflicting_docs_path", message, store=names[store_id]))
    if errors:
        raise InvalidRun(errors)
    prepared: dict[int, PreparedStore] = {}
    for store_id, paths in docs_paths.items():
        docs_path = paths[0] if paths else None
        try:
            prepared[store_id] = prepare_store(
                client, store_id, names[store_id], docs_path, upload=upload, max_upload_mb=max_upload_mb
            )
        except InvalidRun as exc:
            errors += exc.errors
    if errors:
        raise InvalidRun(errors)
    for ready in prepared.values():  # as late as possible: preparing another store can take minutes
        check_files_unchanged(ready)
    return {key: prepared[store_id] for key, store_id in store_ids.items()}


def _resolve_gold(question: dict[str, Any], store: PreparedStore) -> set[int]:
    gold: set[int] = set()
    errors = []
    for reference in extract_gold_doc_ids(question):
        matches = resolve_gold_document(reference, store.inventory, store.docs_path)
        if len(matches) != 1:
            found = f"matches {len(matches)} documents" if matches else "is missing"
            message = f"Gold document {reference} of question {question['id']} {found} in store {store.name}"
            errors.append(run_error("invalid_gold_document", message, question=question["id"], document=reference))
        gold |= matches
    if errors:
        raise InvalidRun(errors)
    return gold


def _score(question: dict[str, Any], gold_ids: set[int], store: PreparedStore, answer: ChatAnswer) -> dict[str, Any]:
    """Metrics of one row. An incomplete answer earns nothing but stays in every denominator."""
    gold = question.get("answer")
    aliases = list(question.get("aliases") or [])
    unanswerable = bool(question.get("unanswerable")) or gold in (None, "")
    ok = answer.status == "ok"
    em, f1 = em_f1(answer.text, gold, aliases) if ok and not unanswerable else (0.0, 0.0)
    citations = score_citations(answer.citations, gold_ids, store.inventory, store.id)
    return {
        "pred_answer": answer.text,
        "gold_answer": gold,
        "aliases": aliases,
        "unanswerable": unanswerable,
        "em": em,
        "f1": f1,
        "refusal_ok": refusal_ok(answer.text if ok else "", unanswerable),
        "refusal_class": classify_refusal(answer.text) if ok else None,
        "citation_hit": citations.hit if ok or citations.hit is None else 0,
        "document_recall": citations.recall if ok or citations.recall is None else 0.0,
        "citations": [
            {
                **citation,
                "document_id": document,
                "resolution": reason,
                "store_confirmed": citation.get("storeId") == store.id,
            }
            for citation, document, reason in zip(answer.citations, citations.documents, citations.reasons)
        ],
    }


def _summarize(rows: list[dict[str, Any]]) -> dict[str, Any]:
    ok = [r for r in rows if r["status"] == "ok"]
    answerable = [r for r in rows if not r["unanswerable"]]
    unanswerable = [r for r in rows if r["unanswerable"]]
    with_gold = [r for r in rows if r["citation_hit"] is not None]
    return {
        "count": len(rows),
        "answerable_count": len(answerable),
        "unanswerable_count": len(unanswerable),
        "gold_docs_count": len(with_gold),
        "error_count": len(rows) - len(ok),
        "error_rate": (len(rows) - len(ok)) / len(rows),
        "status_counts": dict(Counter(r["status"] for r in rows)),
        # Over answerable questions. Errors count as 0 in every quality metric.
        "em": mean([r["em"] for r in answerable]) if answerable else None,
        "f1": mean([r["f1"] for r in answerable]) if answerable else None,
        # Over all questions, where an unanswerable question can only score 0.
        "em_all_questions": mean([r["em"] for r in rows]),
        "f1_all_questions": mean([r["f1"] for r in rows]),
        # Over unanswerable questions. Unclear refusals count as 0.
        "refusal_ok_count": sum(r["refusal_ok"] for r in unanswerable),
        "refusal_unclear_count": sum(r["refusal_class"] == "unclear" for r in unanswerable),
        "refusal_rate": mean([r["refusal_ok"] for r in unanswerable]) if unanswerable else None,
        # Over questions with gold documents: any gold document cited, and the share of them.
        "citation_hit_count": sum(r["citation_hit"] for r in with_gold),
        "citation_hit_rate": mean([r["citation_hit"] for r in with_gold]) if with_gold else None,
        "document_recall": mean([r["document_recall"] for r in with_gold]) if with_gold else None,
        "citation_resolution_counts": dict(Counter(c["resolution"] for r in rows for c in r["citations"])),
        # Citations that name a document, although the provider did not say from which store it is.
        "citation_store_unconfirmed_count": sum(
            c["resolution"] == "resolved" and not c["store_confirmed"] for r in rows for c in r["citations"]
        ),
        # Complete answers only, last attempt only.
        "avg_latency_ms": mean([r["latency_ms"] for r in ok]) if ok else None,
        "p95_latency_ms": p95([r["latency_ms"] for r in ok]) if ok else None,
        # All questions, with failed attempts and waits.
        "avg_total_ms": mean([r["total_ms"] for r in rows]),
        "p95_total_ms": p95([r["total_ms"] for r in rows]),
        "total_wait_ms": sum(r["wait_ms"] for r in rows),
        "retry_count": sum(r["attempts"] - 1 for r in rows),
        "models_requested": sorted({r["model_requested"] or "backend default" for r in rows}),
        "models_used": sorted({r["model"] for r in rows if r["model"]}),
    }


def run_benchmark(
    client: ApiClient,
    bench: BenchmarkDef,
    out_dir: Path,
    limit: Optional[int] = None,
    timeout: Optional[float] = None,
    force_skip_upload: bool = False,
    max_upload_mb: int = 25,
    model: Optional[str] = None,
) -> dict[str, Any]:
    """
    Run the benchmark and return the content of summary.json.

    `model` overrides the model of every question. If the data basis is not proven, the
    run ends as invalid before the first question, without quality metrics.
    """
    output = RunOutput(out_dir, bench.name)
    if bench.ignored_options:
        print(f"[warn] ignored, because the chat API has no such option: {', '.join(bench.ignored_options)}")
    limits = [n for n in (limit, bench.max_questions) if n is not None]
    try:
        questions, all_keys = _load_questions(bench.questions_path, min(limits) if limits else None)
        upload = not (bench.skip_upload or force_skip_upload)
        stores = _prepare_stores(client, bench, questions, all_keys, upload, max_upload_mb)
        gold_ids = [_resolve_gold(q, stores[q.get("store") or None]) for q in questions]
    except InvalidRun as exc:
        return output.write_invalid(exc.errors)
    except (httpx.HTTPError, httpx.InvalidURL, ValueError) as exc:  # ValueError: a reply that is no JSON
        return output.write_invalid([run_error("backend_error", f"{type(exc).__name__}: {exc}")])

    def run_one(question: dict[str, Any], gold: set[int]) -> dict[str, Any]:
        store = stores[question.get("store") or None]
        requested = model or question.get("model") or bench.model
        answer = client.ask(store.id, question["question"], timeout=timeout, model=requested)
        return {
            "run_id": output.head["run_id"],
            "bench": bench.name,
            "store_display_name": store.name,
            "store_id": store.id,
            "content_verified": store.content_verified,
            **{key: question.get(key) for key in ("id", "question", "domain", "difficulty", "context_doc")},
            "expected_behavior": question.get("expected_behavior"),
            **_score(question, gold, store, answer),
            "latency_ms": answer.latency_ms,
            "total_ms": answer.total_ms,
            "wait_ms": answer.wait_ms,
            "attempts": answer.attempts,
            "status": answer.status,
            "model_requested": requested,
            "model": answer.model,
        }

    with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, bench.concurrency)) as executor:
        futures = [executor.submit(run_one, q, gold) for q, gold in zip(questions, gold_ids)]
        for completed, future in enumerate(concurrent.futures.as_completed(futures), 1):
            future.result()
            if completed % 10 == 0 or completed == len(futures):
                print(f"[progress] {completed}/{len(futures)} completed")
        rows = [future.result() for future in futures]

    metrics = _summarize(rows)
    checked = {store.id: store for store in stores.values()}
    unverified = sorted(store.name for store in checked.values() if not store.content_verified)
    errors = [
        run_error("unverified_store", f"Store {name} has no docs_path, so its content is not proven", store=name)
        for name in unverified
    ]
    status = "unverified"
    changes = []
    for store in checked.values():
        try:
            changed = check_unchanged(client, store)
        except (httpx.HTTPError, ValueError) as exc:
            message = f"Cannot check store {store.name} after the questions: {type(exc).__name__}: {exc}"
            changed = [run_error("backend_error", message, store=store.name)]
        if changed:
            changes += changed
            for row in rows:
                row["content_verified"] = row["content_verified"] and row["store_id"] != store.id
    if changes:
        status, errors = "invalid", changes + errors
    output.write_rows(rows)
    if errors:
        # Nested, so that nobody compares these numbers with those of a verified run by mistake.
        result = {"status": status, "valid": False, "errors": errors, "diagnostics": metrics}
        for error in errors:
            print(f"[{status}] {error['message']}; metrics are for diagnosis only", file=sys.stderr)
    else:
        status = "completed_with_errors" if metrics["error_count"] else "completed"
        result = {"status": status, "valid": True, **metrics}
    summary = output.write_summary({"content_verified": not errors, "ignored_options": bench.ignored_options, **result})
    print(f"[done] wrote results.jsonl, results.csv and summary.json to {out_dir}")
    print(
        f"[{'diagnostics' if errors else 'metrics'}] answerable={metrics['answerable_count']} "
        f"EM={metrics['em']} F1={metrics['f1']} "
        f"citation_hits={metrics['citation_hit_count']}/{metrics['gold_docs_count']} "
        f"refusals={metrics['refusal_ok_count']}/{metrics['unanswerable_count']} "
        f"errors={metrics['error_count']}/{metrics['count']}"
    )
    return summary


class _UsageError(Exception):
    pass


class _ArgumentParser(argparse.ArgumentParser):
    """Raises instead of ending the process, so that main() can still invalidate old results."""

    def error(self, message: str) -> NoReturn:
        raise _UsageError(message)


def _default_out_dir(bench: str) -> Path:
    return Path("artifacts/benchmarks") / bench


def _out_dir(value: str) -> str:
    if not value:  # for example an unset variable: --out-dir "$RESULTS"
        raise argparse.ArgumentTypeError("the folder has no name")
    return value


def _misspelled(option: str, known: Iterable[str]) -> list[str]:
    """The known option that a wrong one clearly means. "--base-dir" is another word, not a misspelled "--base-url"."""

    def likeness(other: str) -> float:
        pairs = list(zip(words, other[2:].split("-"), strict=True)) if other.count("-") == len(words) + 1 else []
        return min((difflib.SequenceMatcher(None, *pair).ratio() for pair in pairs), default=0)

    words = option.lstrip("-").lower().replace("_", "-").split("-")
    best = max(known, key=likeness)
    return [best] if likeness(best) >= 0.8 else []


def _intended_output(argv: list[str]) -> Optional[tuple[Path, str]]:
    """
    Output folder and benchmark of a command line that is wrong elsewhere. None if that is not certain.

    Results of an earlier run are lost if this is a wrong guess. So it must be certain that a
    run was meant and no help, and that no part of the command line could mean another folder.
    An unknown option is harmless only if it is clearly a misspelled other option.
    """
    nargs = {option: action.nargs for action in _parser()._actions for option in action.option_strings}
    out_dir, bench = "", DEFAULT_BENCH
    rest = list(argv)
    while rest:
        option, has_value, value = rest.pop(0).partition("=")
        if not option.startswith("-") or option == "--":
            return None  # belongs to no option
        # Abbreviations count as in the real parser.
        meant = [option] if option in nargs else [known for known in nargs if known.startswith(option)]
        if option.startswith("-h") or "--help" in meant:
            return None
        misspelled = not meant
        if misspelled:
            meant = _misspelled(option, nargs)
            if not meant or meant == ["--out-dir"]:
                return None
        # Only a flag takes no value. A negative number is a value, everything else with "-" is an option.
        is_flag = nargs[meant[0]] == 0
        if not is_flag and not has_value and rest and re.match(r"$|[^-]|-\d+$|-\d*\.\d+$", rest[0]):
            value = rest.pop(0)
        if meant == ["--out-dir"]:
            if not value:
                return None
            out_dir = value
        elif "--bench" in meant:
            bench = "" if misspelled or len(meant) > 1 else value
    if not out_dir and not bench:
        return None
    return Path(out_dir) if out_dir else _default_out_dir(bench), bench or "unknown"


def _parser() -> _ArgumentParser:
    p = _ArgumentParser(description="Run RAG benchmarks against the local API.")
    p.add_argument("--bench", default=DEFAULT_BENCH, help="Benchmark key from benchmarks.yml")
    p.add_argument("--config", default="scripts/benchmark/benchmarks.yml")
    p.add_argument("--base-url", default=DEFAULT_BASE_URL)
    p.add_argument("--email", help="Email for auth; uses /auth/token unless --password is set")
    p.add_argument("--password", help="Password for /auth/login (optional)")
    p.add_argument("--token", help="Existing bearer token (skips login)")
    p.add_argument("--out-dir", type=_out_dir, help="Output directory (defaults to artifacts/benchmarks/<bench>)")
    p.add_argument("--limit", type=int, help="Limit number of questions")
    p.add_argument(
        "--timeout",
        type=float,
        default=DEFAULT_TIMEOUT_S,
        help="Seconds for a whole chat attempt or the login, from connecting to the last byte (default 60)",
    )
    p.add_argument(
        "--retry-budget",
        type=float,
        default=DEFAULT_RETRY_BUDGET_S,
        help="Seconds a request may wait in total for retries after HTTP 429/500/502/503 (default 150)",
    )
    p.add_argument("--skip-upload", action="store_true", help="Upload nothing; the store is still checked")
    p.add_argument("--max-upload-mb", type=int, default=25, help="Max upload size per file (MB)")
    p.add_argument("--model", help="Model for all questions, before per-question and config models")
    return p


def _start(args: argparse.Namespace) -> tuple[BenchmarkDef, ApiClient]:
    """Read the configuration and log in. Every reason not to start raises InvalidRun."""
    config = _load_config(Path(args.config))
    if args.bench not in config:
        raise InvalidRun([run_error("invalid_config", f"Benchmark {args.bench} not found in {args.config}")])
    try:
        bench = BenchmarkDef.from_dict(args.bench, config[args.bench])
    except (TypeError, ValueError, OverflowError) as exc:
        raise InvalidRun([run_error("invalid_config", f"Benchmark {args.bench}: {exc}")]) from exc
    if not args.token and not args.email:
        message = "Provide --token or --email (with optional --password)"
        raise InvalidRun([run_error("auth_missing", message)])
    options = {"timeout": args.timeout, "retry_budget_s": args.retry_budget}
    if args.token:
        token = args.token.strip()
        if not token or not token.isascii() or not token.isprintable():  # the HTTP library would quote it
            raise InvalidRun([run_error("auth_failed", "The token holds characters that cannot be sent")])
        return bench, ApiClient(args.base_url, token, **options)
    try:
        return bench, ApiClient.from_credentials(args.base_url, args.email, args.password, **options)
    except (httpx.HTTPError, httpx.InvalidURL) as exc:
        raise InvalidRun([run_error("auth_failed", f"{type(exc).__name__}: {exc}")]) from exc


def main() -> int:
    argv, parser = sys.argv[1:], _parser()
    try:
        args = parser.parse_args(argv)
    except _UsageError as exc:
        parser.print_usage(sys.stderr)
        print(f"{parser.prog}: error: {exc}", file=sys.stderr)
        if intended := _intended_output(argv):
            # Without the details: they can quote a password or token from the command line.
            message = "The command line is not valid; the reason was printed when the run was started"
            RunOutput(*intended).write_invalid([run_error("invalid_arguments", message)])
        return 2
    out_dir = Path(args.out_dir) if args.out_dir else _default_out_dir(args.bench)
    output = RunOutput(out_dir, args.bench)  # first, so that old results never outlive a failed start
    try:
        bench, client = _start(args)
    except InvalidRun as exc:
        return exit_code(output.write_invalid(exc.errors))
    return exit_code(
        run_benchmark(
            client,
            bench,
            out_dir=out_dir,
            limit=args.limit,
            force_skip_upload=args.skip_upload,
            max_upload_mb=args.max_upload_mb,
            model=args.model,
        )
    )


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(130)
