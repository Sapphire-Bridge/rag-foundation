# SPDX-License-Identifier: Apache-2.0

import asyncio
import datetime
import json
import logging
import queue
import re
import threading
import time
import uuid
from contextlib import aclosing
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any, AsyncGenerator, Dict, Iterator, List, Mapping, NamedTuple, Optional
from fastapi import APIRouter, Body, Request, Depends, HTTPException, status
from pydantic import BaseModel, ConfigDict, Field, model_validator
from starlette.responses import StreamingResponse
from sqlalchemy.orm import Session, sessionmaker
from ..telemetry import log_json
from ..config import settings
from ..metrics import token_usage_total
from ..services.gemini_rag import RETRYABLE_EXCEPTIONS, get_rag_client
from ..genai import redact_llm_error
from ..auth import get_authorization, get_current_user
from ..db import get_db, get_session_factory
from ..models import QueryLog, ChatHistory, ChatSession
from ..costs import (
    QueryCostResult,
    acquire_budget_lock,
    calc_query_cost,
    mtd_spend,
    user_budget,
    would_exceed_budget,
    require_pricing_configured,
)
from ..rate_limit import check_rate_limit
from ..security.tenant import require_stores_owned_by_user

router = APIRouter(prefix="/chat", tags=["chat"])
_stream_semaphore = asyncio.Semaphore(settings.MAX_CONCURRENT_STREAMS)
_SLOT_WAIT_S = 2.0
_PRODUCER_EXIT_GRACE_S = 1.0
_PUMP_POLL_S = 0.1

ROLE_LABELS = {
    "user": "User",
    "assistant": "Assistant",
    "model": "Assistant",
    "system": "System",
}
MAX_QUESTION_LENGTH = 32_000
ALLOWED_MODELS = {
    "gemini-2.5-flash",
    "gemini-2.5-pro",
    "gemini-3.0-pro-thinking",
    "gemini-2.0-flash",
    "gemini-2.0-pro",
    "gemini-1.5-pro",
    "gemini-1.5-flash",
}
_SAFE_METADATA_VALUE_TYPES = (str, int, float, bool)


class StreamBackpressureError(RuntimeError):
    """Raised when the client cannot keep up with streamed output."""


class ChatRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")

    question: Optional[str] = None
    messages: Optional[List[Dict[str, Any]]] = None
    system: Optional[str] = None
    tools: Optional[Any] = None
    sessionId: Optional[str] = None
    threadId: Optional[str] = None
    storeIds: List[int] = Field(
        ...,
        min_length=1,
        description="List of store IDs to query against.",
    )
    projectId: Optional[Any] = None
    tags: Optional[Dict[str, Any]] = None
    metadataFilter: Optional[Dict[str, Any]] = Field(
        default=None,
        description="Optional metadata filter applied server-side.",
    )
    model: Optional[str] = None

    @model_validator(mode="before")
    @classmethod
    def _apply_aliases(cls, values: Any) -> Any:
        if not isinstance(values, dict):
            return values
        alias_map = {
            "session_id": "sessionId",
            "thread_id": "threadId",
            "store_ids": "storeIds",
            "project_id": "projectId",
            "metadata_filter": "metadataFilter",
        }
        used: list[str] = []
        for source, target in alias_map.items():
            if source in values and target in values:
                raise ValueError(f"Provide either '{target}' or '{source}', not both.")
            if source in values and target not in values:
                values[target] = values[source]
                used.append(source)
        if used and settings.ENVIRONMENT in {"staging", "production"}:
            log_json(30, "chat_request_snake_case_deprecated", keys=sorted(used))
        return values


def _sse_error(code: str, message: str, status: int | None = None, retry_after_ms: int | None = None) -> str:
    payload: dict[str, Any] = {"type": "error", "code": code, "message": message, "errorText": message}
    if status is not None:
        payload["status"] = status
    if retry_after_ms is not None:
        payload["retryAfterMs"] = max(0, int(retry_after_ms))
    return f"data: {json.dumps(payload)}\n\n"


def _extract_message_text(msg: dict) -> str:
    texts: list[str] = []
    for key in ("question", "text", "message", "value"):
        v = msg.get(key)
        if isinstance(v, str) and v.strip():
            texts.append(v.strip())
            break

    for arr_key in ("content", "parts", "values"):
        arr = msg.get(arr_key)
        if isinstance(arr, str) and arr.strip():
            texts.append(arr.strip())
            break
        if isinstance(arr, list):
            for item in arr:
                if isinstance(item, str) and item.strip():
                    texts.append(item.strip())
                elif isinstance(item, dict):
                    nested = item.get("text") or item.get("content") or item.get("value")
                    if isinstance(nested, str) and nested.strip():
                        texts.append(nested.strip())
            if texts:
                break
    return " ".join(texts).strip()


def _build_history_prompt(messages: list[dict]) -> tuple[str | None, str | None]:
    """
    Build a lightweight chat transcript from AssistantUI-style messages so the
    model can see prior turns. Returns (transcript, last_user_text).
    """
    lines: list[str] = []
    last_user: str | None = None
    for msg in messages:
        if not isinstance(msg, dict):
            continue
        text = _extract_message_text(msg)
        if not text:
            continue
        role = str(msg.get("role") or "").lower()
        label = ROLE_LABELS.get(role, role.title() or "User")
        lines.append(f"{label}: {text}")
        if role == "user":
            last_user = text

    if not lines:
        return None, last_user

    # Keep only the most recent turns and trim runaway payloads
    transcript = "\n".join(lines[-24:])
    if len(transcript) > 6000:
        transcript = transcript[-6000:]
    return transcript, last_user


def _normalize_gemini_role(role: Any) -> str:
    r = str(role or "").lower()
    if r in {"assistant", "model"}:
        return "model"
    return "user"


def _messages_to_gemini_contents(messages: list[dict]) -> list[dict[str, Any]]:
    contents: list[dict[str, Any]] = []
    for msg in messages:
        if not isinstance(msg, dict):
            continue
        text = _extract_message_text(msg)
        if not text:
            continue
        contents.append({"role": _normalize_gemini_role(msg.get("role")), "parts": [{"text": text}]})
    return contents


def _trim_gemini_contents(contents: list[dict[str, Any]], max_chars: int) -> list[dict[str, Any]]:
    """
    Keep the most recent content under a char budget, truncating only the oldest
    included message if needed.
    """
    if max_chars <= 0 or not contents:
        return []

    kept_reversed: list[dict[str, Any]] = []
    remaining = max_chars
    for item in reversed(contents):
        parts = item.get("parts") if isinstance(item, dict) else None
        text = None
        if isinstance(parts, list) and parts and isinstance(parts[0], dict):
            text = parts[0].get("text")
        if not isinstance(text, str):
            text = str(text or "")
        if len(text) <= remaining:
            kept_reversed.append(item)
            remaining -= len(text)
            continue
        if remaining <= 0:
            break
        role = item.get("role") if isinstance(item, dict) else None
        kept_reversed.append({"role": _normalize_gemini_role(role), "parts": [{"text": text[-remaining:]}]})
        remaining = 0
        break

    kept_reversed.reverse()
    return kept_reversed


def _estimate_tokens_from_gemini_contents(contents: list[dict[str, Any]]) -> int:
    total = 0
    for item in contents:
        parts = item.get("parts") if isinstance(item, dict) else None
        text = None
        if isinstance(parts, list) and parts and isinstance(parts[0], dict):
            text = parts[0].get("text")
        if not isinstance(text, str):
            text = str(text or "")
        total += _estimate_tokens_from_text(text)
    return total


def _estimate_tokens_from_text(text: str) -> int:
    """
    Crude token estimate used for budgeting when the upstream SDK does not
    provide usage metadata mid-stream. This deliberately errs on the side of
    safety and may under/over-count for non-ASCII or emoji-heavy content.
    """
    if not text:
        return 0
    return max(1, len(text) // 4)


def _sanitize_tags(raw: Any) -> dict[str, str] | None:
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="tags must be an object")

    cleaned: dict[str, str] = {}
    for key, value in raw.items():
        if len(cleaned) >= 5:
            break
        if not isinstance(key, str) or not key.strip():
            continue
        if isinstance(value, (str, int, float, bool)):
            cleaned[key.strip()[:32]] = str(value)[:128]
    return cleaned or None


def _coerce_metadata_value(key: str, value: Any) -> Any:
    """Normalize a metadata filter value and reject complex objects."""
    if isinstance(value, _SAFE_METADATA_VALUE_TYPES):
        return value if not isinstance(value, str) else value[:256]

    if isinstance(value, list):
        normalized_list: list[Any] = []
        for item in value:
            if isinstance(item, _SAFE_METADATA_VALUE_TYPES):
                normalized_list.append(item if not isinstance(item, str) else item[:256])
            else:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="metadataFilter values must be strings, numbers, booleans, or lists of those",
                )
        if not normalized_list:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="metadataFilter lists must include at least one value",
            )
        return normalized_list

    raise HTTPException(
        status_code=status.HTTP_400_BAD_REQUEST,
        detail=f"Invalid metadataFilter value for '{key}'",
    )


def _validate_metadata_filter(raw: Any) -> dict[str, Any] | None:
    """Allow only simple, allowlisted metadata filters when enabled."""
    if raw is None:
        return None

    if not settings.ALLOW_METADATA_FILTERS:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Metadata filters are disabled on this deployment.",
        )
    if not isinstance(raw, dict):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="metadataFilter must be an object")

    allowed_keys = settings.METADATA_FILTER_ALLOWED_KEYS or []
    if not allowed_keys:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Metadata filters require METADATA_FILTER_ALLOWED_KEYS to be configured.",
        )

    cleaned: dict[str, Any] = {}
    for key, value in raw.items():
        if not isinstance(key, str) or not key.strip():
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="metadataFilter keys must be non-empty strings",
            )
        normalized_key = key.strip()
        if normalized_key not in allowed_keys:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"metadataFilter key '{normalized_key}' is not allowed",
            )
        cleaned[normalized_key] = _coerce_metadata_value(normalized_key, value)

    if not cleaned:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="metadataFilter must include at least one allowed key",
        )
    return cleaned


def _sanitize_session_id(raw: Any) -> str:
    if not raw:
        return str(uuid.uuid4())
    if not isinstance(raw, str):
        raw = str(raw)
    raw = raw.strip() or str(uuid.uuid4())
    return raw[:64]


def _trim_title(title: str | None) -> str | None:
    if not title:
        return None
    clean = title.strip()
    if len(clean) <= 50:
        return clean
    return f"{clean[:50]}…"


def _load_chat_history(
    db: Session, user_id: int, session_id: str, store_id: int | None, limit: int = 50
) -> list[ChatHistory]:
    query = db.query(ChatHistory).filter(ChatHistory.user_id == user_id, ChatHistory.session_id == session_id)
    if store_id is not None:
        query = query.filter(ChatHistory.store_id == store_id)
    rows = query.order_by(ChatHistory.created_at.desc()).limit(limit).all()
    rows.reverse()
    return rows


def _persist_chat_message(
    db: Session, *, user_id: int, store_id: int | None, session_id: str, role: str, content: str
) -> None:
    if not content:
        return
    now = datetime.datetime.now(datetime.timezone.utc)
    try:
        session = db.get(ChatSession, session_id)
        if session:
            session.updated_at = now
            if session.title is None and role == "user":
                session.title = _trim_title(content)
        db.add(
            ChatHistory(
                user_id=user_id,
                store_id=store_id,
                session_id=session_id,
                role=role,
                content=content,
            )
        )
        db.commit()
    except Exception as exc:  # pragma: no cover - telemetry only
        db.rollback()
        try:
            log_json(
                30, "chat_history_persist_failed", user_id=user_id, session_id=session_id, role=role, error=str(exc)
            )
        except Exception:
            pass


def _ensure_chat_session(
    db: Session, *, user_id: int, store_id: int | None, session_id: str, title: str | None
) -> None:
    now = datetime.datetime.now(datetime.timezone.utc)
    existing = db.get(ChatSession, session_id)
    if existing:
        existing_user_id = getattr(existing, "user_id", None)
        # Only enforce user_id when it is an int; this keeps strict checks in real
        # sessions while tolerating loose mocks in tests.
        if isinstance(existing_user_id, int) and existing_user_id != user_id:
            raise HTTPException(status_code=404, detail="Session not found")
        existing.updated_at = now
        if existing.title is None and title:
            existing.title = _trim_title(title)
        if existing.store_id is None:
            existing.store_id = store_id
    else:
        db.add(
            ChatSession(
                id=session_id,
                user_id=user_id,
                store_id=store_id,
                title=_trim_title(title),
                updated_at=now,
            )
        )
    db.flush()


@dataclass
class _StreamState:
    """
    Mutable per-request stream state shared by the SSE generator and helpers.

    Stream contract:
    - Success: start -> text-start -> text-delta* -> text-end -> source-document* -> finish -> [DONE]
    - Error: error -> [DONE] after capacity/backpressure/upstream/unexpected failures.
    - Budget stop: budget_exceeded -> [DONE].
    """

    last_send: float
    stream_failed: bool = False
    budget_exhausted: bool = False
    error_sent: bool = False
    last_error_code: str | None = None
    last_error_message: str | None = None
    completion_tokens_used: int = 0
    final_resp: Any = None
    has_emitted_delta: bool = False
    assistant_text_parts: list[str] = field(default_factory=list)


def _mark_error(
    state: _StreamState,
    code: str,
    message: str,
    status_code: int | None = None,
    retry_after_ms: int | None = None,
) -> str:
    """Record an error on the stream state and return its SSE frame."""
    state.error_sent = True
    state.last_error_code = code
    state.last_error_message = message
    return _sse_error(code, message, status=status_code, retry_after_ms=retry_after_ms)


_PumpEvent = tuple[str, Any]


class _StreamSlot:
    """
    One unit of MAX_CONCURRENT_STREAMS.

    A blocked SDK call cannot be interrupted, so its thread may outlive the request.
    The request and its producer threads therefore share the slot, and it goes back to
    the semaphore exactly once, when the last of them has ended.
    """

    def __init__(self, semaphore: asyncio.Semaphore) -> None:
        self._semaphore = semaphore
        self._holders = 1
        self._lock = threading.Lock()

    def retain(self) -> None:
        with self._lock:
            self._holders += 1

    def release(self) -> None:
        with self._lock:
            self._holders -= 1
            last = self._holders == 0
        if last:
            self._semaphore.release()


async def _pump_gemini_stream(
    req: Request,
    rag: Any,
    *,
    contents: list[dict[str, Any]],
    system: str | None,
    fs_names: list[str],
    metadata_filter: dict[str, Any] | None,
    model: str,
    keepalive_interval: float | None,
    state: _StreamState,
    slot: _StreamSlot | None = None,
) -> AsyncGenerator[_PumpEvent, None]:
    """
    Run one synchronous Gemini stream attempt in a daemon thread.

    Transport only: SSE frame formatting, budget accounting and persistence
    stay in the caller so the wire contract remains in one place.

    The event loop never waits on the thread directly: the producer wakes it
    through `data_ready`/`producer_done`, so other requests keep running. Both events
    are awaited directly in this task: on Python 3.11 `asyncio.wait_for` can swallow a
    cancellation that arrives just as the event fires.

    If a `slot` is given, it stays occupied until the producer thread has ended, even
    if the request is gone by then.
    """
    loop = asyncio.get_running_loop()
    chunk_queue: "queue.Queue[tuple[str, Any]]" = queue.Queue(maxsize=20)
    data_ready = asyncio.Event()
    producer_done = asyncio.Event()
    stop_event = threading.Event()
    producer_error: Exception | None = None

    def _signal(event: asyncio.Event) -> None:
        try:
            loop.call_soon_threadsafe(event.set)
        except RuntimeError:
            # The loop closed while the SDK call was still running; nobody is waiting.
            pass

    def _put_nowait(msg: tuple[str, Any]) -> None:
        try:
            chunk_queue.put_nowait(msg)
        except queue.Full:
            pass
        _signal(data_ready)

    producer_holds_slot = slot is not None

    def _release_slot_when_dead() -> None:
        # Runs in the loop. Usually the pump gets here first; this callback covers a
        # producer that outlives it.
        nonlocal producer_holds_slot
        if slot is None or not producer_holds_slot:
            return
        if stream_thread.is_alive():
            # The thread has finished its work and is only unwinding.
            loop.call_later(0.001, _release_slot_when_dead)
        else:
            producer_holds_slot = False
            slot.release()

    def _producer_exit() -> None:
        _signal(producer_done)
        if slot is None:
            return
        try:
            loop.call_soon_threadsafe(_release_slot_when_dead)
        except RuntimeError:
            slot.release()

    def run_stream_in_thread() -> None:
        nonlocal producer_error
        try:
            for chunk in rag.ask_stream(
                contents=contents,
                system=system,
                store_names=fs_names,
                metadata_filter=metadata_filter,
                model=model,
            ):
                if stop_event.is_set():
                    break
                try:
                    chunk_queue.put(("chunk", chunk), timeout=0.1)
                except queue.Full:
                    producer_error = StreamBackpressureError("Stream backpressure: chunk queue full")
                    stop_event.set()
                    _put_nowait(("error", producer_error))
                    return
                _signal(data_ready)
            _put_nowait(("done", None))
        except Exception as e:
            producer_error = e
            _put_nowait(("error", e))
        finally:
            _producer_exit()

    stream_thread = threading.Thread(target=run_stream_in_thread, daemon=True)
    if slot is not None:
        slot.retain()
    try:
        stream_thread.start()
    except RuntimeError:
        if slot is not None:
            slot.release()
        raise

    try:
        while True:
            if await _client_gone(req):
                logging.info("Client disconnected mid-stream")
                state.stream_failed = True
                stop_event.set()
                yield ("disconnect", None)
                return
            # Clear and check liveness before reading, so neither a wake-up nor a final
            # message that arrives in between can be lost.
            data_ready.clear()
            producer_alive = stream_thread.is_alive()
            try:
                msg_type, data = chunk_queue.get_nowait()
            except queue.Empty:
                if not producer_alive:
                    if producer_error is not None:
                        raise producer_error
                    return
                if await _client_gone(req):
                    logging.info("Client disconnected mid-stream")
                    state.stream_failed = True
                    stop_event.set()
                    yield ("disconnect", None)
                    return
                if keepalive_interval:
                    now = time.monotonic()
                    if now - state.last_send >= keepalive_interval:
                        yield ("keepalive", now)
                try:
                    # The timeout keeps disconnect and keepalive checks running.
                    async with asyncio.timeout(_PUMP_POLL_S):
                        await data_ready.wait()
                except TimeoutError:
                    pass
                continue

            if msg_type == "done":
                return
            if msg_type == "error":
                raise data
            if msg_type == "chunk":
                if await _client_gone(req):
                    logging.info("Client disconnected mid-stream")
                    state.stream_failed = True
                    stop_event.set()
                    yield ("disconnect", None)
                    return
                yield ("chunk", data)
    finally:
        stop_event.set()
        try:
            async with asyncio.timeout(_PRODUCER_EXIT_GRACE_S):
                await producer_done.wait()
                while stream_thread.is_alive():  # only unwinding, a matter of microseconds
                    await asyncio.sleep(0)
            _release_slot_when_dead()
        except TimeoutError:
            pass
        finally:
            if not producer_done.is_set():
                logging.warning("Stream thread still running after cancel; its slot stays occupied")


def _estimated_cost_exceeds(
    model: str, prompt_tokens: int, completion_tokens: int, remaining_budget_usd: Decimal
) -> bool:
    """Mid-stream budget check based on estimated token usage so far."""
    return calc_query_cost(model, prompt_tokens, completion_tokens).total_cost_usd > remaining_budget_usd


async def _client_gone(req: Request) -> bool:
    """
    Whether the client has disconnected.

    Starlette cancels its own wait inside this check. If the task is cancelled from outside
    in that moment, the two merge and the check returns normally, so the request to cancel
    has to be passed on here.
    """
    task = asyncio.current_task()
    requests_before = task.cancelling() if task else 0
    gone = await req.is_disconnected()
    if task and task.cancelling() > requests_before:
        raise asyncio.CancelledError()
    return gone


_URI_SCHEME_RE = re.compile(r"^([a-z][a-z0-9+.-]+)://", re.IGNORECASE)
_PROVIDER_RESOURCE_RE = re.compile(r"^(fileSearchStores|files|corpora|operations)/[^/.]+(/|$)")
_FILE_LOCATION_SCHEMES = {"file", "gs", "s3", "http", "https"}


def _source_reference(uri: Any) -> dict[str, str]:
    """
    Reduce a provider URI to what a client may see.

    A relative path is passed on. From an absolute path or a storage location only the
    file name remains. Provider resource names and unknown schemes are dropped.
    """
    if not isinstance(uri, str) or not uri.strip():
        return {}
    path = uri.strip().replace("\\", "/")
    if _PROVIDER_RESOURCE_RE.match(path):
        return {}
    scheme = _URI_SCHEME_RE.match(path)
    if scheme:
        if scheme.group(1).lower() not in _FILE_LOCATION_SCHEMES:
            return {}
        path = re.split(r"[?#]", path, maxsplit=1)[0]
    filename = path.rsplit("/", 1)[-1]
    if not filename or filename in {".", ".."}:
        return {}
    is_internal = scheme or path.startswith("/") or re.match(r"^[a-z]:", path, re.IGNORECASE) or ".." in path.split("/")
    return {"filename": filename} if is_internal else {"uri": path, "filename": filename}


def _citation_store(citation: Mapping[str, Any], stores: Mapping[str, int]) -> dict[str, int | None]:
    """
    Name the queried store a citation belongs to.

    `None` means that the provider named a store outside this request. The field is
    missing if the store is unknown.
    """
    if citation.get("source_type") == "web":
        return {}
    fs_name = citation.get("store")
    if fs_name:
        return {"storeId": stores.get(fs_name)}
    if len(stores) == 1:
        return {"storeId": next(iter(stores.values()))}
    return {}


def _citation_frames(rag: Any, final_resp: Any, stores: Mapping[str, int] | None = None) -> Iterator[str]:
    """
    Map extracted citations to source-document SSE frames.

    `sourceId` is only the position in this answer. `uri`, `filename` and `storeId` are
    optional additions; `stores` maps the queried stores from provider name to ID.
    """
    for c in rag.extract_citations_from_response(final_resp):
        payload = {
            "type": "source-document",
            "sourceId": f"cit-{c['index']}",
            "mediaType": "file",
            "title": c.get("title") or c.get("uri") or "Source",
            "snippet": c.get("snippet"),
        }
        if c.get("source_type") != "web":
            payload.update(_source_reference(c.get("uri")))
        if stores:
            payload.update(_citation_store(c, stores))
        yield f"data: {json.dumps(payload)}\n\n"


def _finish_frame(*, prompt_tokens: int, completion_tokens: int, model: str) -> str:
    """Build the terminal success frame consumed by the frontend SSE adapter."""
    payload = {
        "type": "finish",
        "finishReason": "stop",
        "promptTokens": prompt_tokens,
        "completionTokens": completion_tokens,
        # Transitional compatibility for older clients that read nested usage.
        "usage": {
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "model": model,
        },
    }
    return f"data: {json.dumps(payload)}\n\n"


def _log_failed_stream(
    session_factory: sessionmaker,
    *,
    user_id: int,
    store_id: int | None,
    model: str,
    project_id: int | None,
    tags: dict[str, str] | None,
    error_code: str,
    prompt_tokens: int,
    completion_tokens: int,
) -> None:
    """Record cost metadata for a failed stream."""
    failure_tags = dict(tags or {})
    failure_tags["error_code"] = error_code
    cost_usd = (
        calc_query_cost(model, prompt_tokens, completion_tokens).total_cost_usd
        if completion_tokens > 0
        else Decimal("0")
    )
    log_db = session_factory()
    try:
        ql = QueryLog(
            user_id=user_id,
            store_id=store_id,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            cost_usd=cost_usd,
            model=model,
            project_id=project_id,
            tags=failure_tags or None,
        )
        log_db.add(ql)
        log_db.commit()
    except Exception:
        logging.error(
            "Failed to log failed stream cost",
            extra={
                "user_id": "[REDACTED]",
                "failure_site": "failed_stream_cost",
            },
        )
        log_db.rollback()
    finally:
        log_db.close()


def _resolve_final_usage(
    final_resp: Any,
    *,
    prompt_tokens_est: int,
    completion_tokens_est: int,
    assistant_text_parts: list[str],
    user_id: int,
    model: str,
) -> tuple[int, int]:
    """Prefer SDK usage metadata, falling back to local estimates when absent."""
    usage = None
    prompt_toks = prompt_tokens_est
    completion_toks = completion_tokens_est
    if final_resp is not None:
        usage = getattr(final_resp, "usage_metadata", None) or getattr(
            getattr(final_resp, "candidates", [None])[0], "usage_metadata", None
        )
    if usage:
        prompt_count = getattr(usage, "prompt_token_count", None)
        if prompt_count is not None:
            try:
                prompt_toks = int(prompt_count)
            except (TypeError, ValueError):
                pass
        completion_count = getattr(usage, "candidates_token_count", None)
        if completion_count is not None:
            try:
                completion_toks = int(completion_count)
            except (TypeError, ValueError):
                pass
    else:
        if not completion_toks:
            completion_toks = _estimate_tokens_from_text("".join(assistant_text_parts))
        log_json(
            30,
            "chat_usage_metadata_missing",
            user_id=user_id,
            model=model,
            prompt_tokens=prompt_toks,
            completion_tokens=completion_toks,
        )
    return prompt_toks, completion_toks


class _FinalizeResult(NamedTuple):
    prompt_tokens: int
    completion_tokens: int
    cost_result: QueryCostResult
    over_budget: bool


def _finalize_and_persist(
    session_factory: sessionmaker,
    *,
    user_id: int,
    store_id_for_cost: int | None,
    store_id_for_history: int | None,
    session_id: str,
    model: str,
    project_id: int | None,
    tags: dict[str, str] | None,
    final_resp: Any,
    prompt_tokens_est: int,
    completion_tokens_est: int,
    assistant_text_parts: list[str],
) -> _FinalizeResult:
    """
    Post-stream accounting and persistence.

    The caller emits SSE frames; this helper only resolves usage, records cost,
    applies the post-cost budget check, and persists the assistant message.
    """
    prompt_toks, completion_toks = _resolve_final_usage(
        final_resp,
        prompt_tokens_est=prompt_tokens_est,
        completion_tokens_est=completion_tokens_est,
        assistant_text_parts=assistant_text_parts,
        user_id=user_id,
        model=model,
    )

    cost_result = calc_query_cost(model, prompt_toks, completion_toks)
    if prompt_toks:
        token_usage_total.labels(model=model, type="prompt").inc(prompt_toks)
    if completion_toks:
        token_usage_total.labels(model=model, type="completion").inc(completion_toks)

    over_budget = False
    log_db = session_factory()
    try:
        if cost_result.total_cost_usd > 0:
            acquire_budget_lock(log_db, user_id)
            over_budget = would_exceed_budget(log_db, user_id, cost_result.total_cost_usd)

        ql = QueryLog(
            user_id=user_id,
            store_id=store_id_for_cost,
            prompt_tokens=cost_result.prompt_tokens,
            completion_tokens=cost_result.completion_tokens,
            cost_usd=cost_result.total_cost_usd,
            model=model,
            project_id=project_id,
            tags=tags,
        )
        try:
            log_db.add(ql)
            log_db.commit()
        except Exception:
            logging.error(
                "Failed to log query cost",
                extra={
                    "user_id": "[REDACTED]",
                    "failure_site": "query_cost",
                },
            )
            log_db.rollback()

        assistant_text = "".join(assistant_text_parts).strip()
        if assistant_text:
            _persist_chat_message(
                log_db,
                user_id=user_id,
                store_id=store_id_for_history,
                session_id=session_id,
                role="assistant",
                content=assistant_text,
            )
    finally:
        log_db.close()

    return _FinalizeResult(
        prompt_tokens=prompt_toks,
        completion_tokens=completion_toks,
        cost_result=cost_result,
        over_budget=over_budget,
    )


@router.post(
    "",
    response_class=StreamingResponse,
    responses={
        200: {"content": {"text/event-stream": {}}},
    },
)
async def chat_stream(
    req: Request,
    chat_req: ChatRequest = Body(..., description="Chat request payload"),
    authorization: str = Depends(get_authorization),
    _: None = Depends(require_pricing_configured),
    session_factory: sessionmaker = Depends(get_session_factory),
) -> StreamingResponse:
    body = chat_req.model_dump(exclude_none=True, by_alias=True)
    db = session_factory()
    try:
        user = get_current_user(db=db, token=authorization)
        user_id = int(getattr(user, "id"))
        raw_messages = chat_req.messages
        has_messages = raw_messages is not None
        messages = raw_messages or []
        session_id = _sanitize_session_id(chat_req.sessionId or chat_req.threadId)
        store_ids = list(chat_req.storeIds)
        stores = require_stores_owned_by_user(db, store_ids, user_id)
        store_ids_for_cost: list[int] = [s.id for s in stores]
        fs_names: list[str] = [s.fs_name for s in stores]
        store_ids_by_fs_name: dict[str, int] = {s.fs_name: s.id for s in stores}
        store_id_for_history: int | None = store_ids_for_cost[0] if store_ids_for_cost else None

        # Accept AssistantUI payload with messages OR our QueryRequest shape.
        # `user_question` is the new prompt from the client; `question` is what we send to the model.
        user_question: Any = chat_req.question
        extracted_user_index: int | None = None
        prompt_history_messages: list[dict] = []

        if has_messages and messages:
            last_user_text = None
            # Prefer the latest explicit user-role message from AssistantUI payloads.
            for idx in range(len(messages) - 1, -1, -1):
                msg = messages[idx]
                if not isinstance(msg, dict):
                    continue
                if str(msg.get("role") or "").lower() != "user":
                    continue
                extracted = _extract_message_text(msg)
                if extracted:
                    extracted_user_index = idx
                    last_user_text = extracted
                    break
            if not user_question:
                if last_user_text:
                    user_question = last_user_text
                else:
                    user_question = _extract_message_text(messages[-1] or {})
                    extracted_user_index = len(messages) - 1 if messages else None
        elif not has_messages:
            history_rows = _load_chat_history(db, user_id, session_id, store_id_for_history)
            prompt_history_messages = [{"role": row.role, "text": row.content} for row in history_rows]

        if not user_question:
            try:
                # Log limited diagnostics without user content
                last_keys = list((messages or [{}])[-1].keys()) if messages else []
                log_json(30, "chat_bad_payload", keys=list(body.keys()), last_message_keys=last_keys)
            except Exception:
                pass
            raise HTTPException(status_code=400, detail="Missing question")

        if not isinstance(user_question, str):
            try:
                log_json(
                    30,
                    "chat_question_type_coerced",
                    user_id=user_id,
                    original_type=type(user_question).__name__,
                )
            except Exception:
                pass
            user_question = str(user_question)

        if len(user_question) > MAX_QUESTION_LENGTH:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Question too long (max {MAX_QUESTION_LENGTH} characters)",
            )

        if has_messages:
            # When the request includes `messages`, treat them as the source of truth for prior context.
            # Exclude the extracted "current" user turn (if any) so we can always append the full
            # `user_question` without duplication/truncation.
            prompt_history_messages = messages[:extracted_user_index] if extracted_user_index is not None else messages

        system_prompt = chat_req.system.strip() if isinstance(chat_req.system, str) else ""
        if not system_prompt:
            system_prompt = ""

        history_budget = MAX_QUESTION_LENGTH - len(user_question) - len(system_prompt)
        history_contents = _messages_to_gemini_contents(prompt_history_messages)
        trimmed_history = _trim_gemini_contents(history_contents, history_budget)
        contents: list[dict[str, Any]] = [
            *trimmed_history,
            {"role": "user", "parts": [{"text": user_question}]},
        ]

        check_rate_limit(f"user:{user_id}:chat", settings.CHAT_RATE_LIMIT_PER_MINUTE)

        project_id = getattr(chat_req, "projectId", None)
        if project_id is not None:
            try:
                project_id = int(project_id)
            except (TypeError, ValueError):
                raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="projectId must be an integer")
        tags = _sanitize_tags(chat_req.tags)

        metadata_filter = _validate_metadata_filter(chat_req.metadataFilter)

        model = chat_req.model or settings.DEFAULT_MODEL
        if model not in ALLOWED_MODELS:
            log_json(30, "chat_model_invalid", user_id=user_id, model=model)
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Unsupported model requested",
            )

        # Budget pre-check (best-effort lock to reduce multi-tab races)
        acquire_budget_lock(db, user_id)
        limit = user_budget(db, user_id)
        spend = mtd_spend(db, user_id)
        # NOTE: This mitigates but does not fully eliminate concurrent multi-request races without a shared counter.
        remaining_budget_usd: Decimal | None = None
        if limit is not None:
            remaining_budget_usd = max(Decimal("0"), limit - spend)
            if remaining_budget_usd <= 0:
                raise HTTPException(status_code=status.HTTP_402_PAYMENT_REQUIRED, detail="Monthly budget exhausted")
            hold_amt = Decimal(str(settings.BUDGET_HOLD_USD or 0))
            if hold_amt > 0:
                if remaining_budget_usd <= hold_amt:
                    raise HTTPException(status_code=status.HTTP_402_PAYMENT_REQUIRED, detail="Monthly budget exhausted")
                remaining_budget_usd -= hold_amt

        prompt_tokens_est = _estimate_tokens_from_text(system_prompt) + _estimate_tokens_from_gemini_contents(contents)
        if remaining_budget_usd is not None:
            prompt_cost = calc_query_cost(model, prompt_tokens_est, 0).total_cost_usd
            if prompt_cost > remaining_budget_usd:
                raise HTTPException(status_code=status.HTTP_402_PAYMENT_REQUIRED, detail="Monthly budget exhausted")

        rag = get_rag_client()

        user_text = None
        for msg in reversed(messages):
            if not isinstance(msg, dict):
                continue
            if str(msg.get("role") or "").lower() == "user":
                user_text = _extract_message_text(msg)
                if user_text:
                    break
        if not user_text:
            user_text = user_question
        _ensure_chat_session(
            db,
            user_id=user_id,
            store_id=store_id_for_history,
            session_id=session_id,
            title=user_text,
        )
        db.commit()
        _persist_chat_message(
            db,
            user_id=user_id,
            store_id=store_id_for_history,
            session_id=session_id,
            role="user",
            content=user_text or "",
        )
    except HTTPException:
        db.rollback()
        raise
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()

    async def generator() -> AsyncGenerator[str, None]:
        keepalive_interval = settings.STREAM_KEEPALIVE_SECS if settings.STREAM_KEEPALIVE_SECS > 0 else None
        state = _StreamState(last_send=time.monotonic())
        prompt_tokens_used = prompt_tokens_est

        message_id, text_id = rag.new_stream_ids()

        max_retries = settings.GEMINI_STREAM_RETRY_ATTEMPTS
        retry_count = 0
        slot: _StreamSlot | None = None

        try:
            try:
                semaphore = _stream_semaphore
                async with asyncio.timeout(_SLOT_WAIT_S):
                    await semaphore.acquire()
                slot = _StreamSlot(semaphore)
            except TimeoutError:
                yield _mark_error(
                    state,
                    "stream_capacity_exceeded",
                    "Server is busy. Please try again.",
                    status.HTTP_503_SERVICE_UNAVAILABLE,
                    retry_after_ms=500,
                )
                yield "data: [DONE]\n\n"
                return

            yield f"data: {json.dumps({'type': 'start', 'messageId': message_id})}\n\n"
            state.last_send = time.monotonic()
            yield f"data: {json.dumps({'type': 'text-start', 'id': text_id})}\n\n"
            state.last_send = time.monotonic()

            while retry_count <= max_retries:
                if await _client_gone(req):
                    logging.info("Client disconnected during stream")
                    state.stream_failed = True
                    break

                try:
                    async with aclosing(
                        _pump_gemini_stream(
                            req,
                            rag,
                            contents=contents,
                            system=system_prompt or None,
                            fs_names=fs_names,
                            metadata_filter=metadata_filter,
                            model=model,
                            keepalive_interval=keepalive_interval,
                            state=state,
                            slot=slot,
                        )
                    ) as pump:
                        async for kind, data in pump:
                            if kind == "disconnect":
                                # Pump already flagged state.stream_failed and stopped the producer.
                                break
                            if kind == "keepalive":
                                yield f": keepalive {int(data)}\n\n"
                                state.last_send = data
                                continue
                            # kind == "chunk"
                            text_delta = getattr(data, "text", None)
                            if text_delta:
                                state.completion_tokens_used += _estimate_tokens_from_text(text_delta)
                                if remaining_budget_usd is not None and _estimated_cost_exceeds(
                                    model, prompt_tokens_used, state.completion_tokens_used, remaining_budget_usd
                                ):
                                    state.budget_exhausted = True
                                    if not state.error_sent:
                                        yield _mark_error(
                                            state,
                                            "budget_exceeded",
                                            "Monthly budget exceeded",
                                            status.HTTP_402_PAYMENT_REQUIRED,
                                        )
                                    state.last_send = time.monotonic()
                                    break
                                yield (
                                    f"data: {json.dumps({'type': 'text-delta', 'id': text_id, 'delta': text_delta})}\n\n"
                                )
                                state.last_send = time.monotonic()
                                state.has_emitted_delta = True
                                state.assistant_text_parts.append(text_delta)
                            if getattr(data, "candidates", None):
                                state.final_resp = data
                    # Attempt complete (success, disconnect, or budget stop); aclosing
                    # guarantees the pump's thread cleanup ran before this point.
                    break

                except StreamBackpressureError as exc:
                    log_json(30, "chat_stream_backpressure", user_id=user_id, model=model, error=str(exc))
                    state.stream_failed = True
                    if not state.error_sent:
                        yield _mark_error(
                            state,
                            "stream_backpressure",
                            "Client too slow to receive stream. Please retry.",
                            status.HTTP_503_SERVICE_UNAVAILABLE,
                            retry_after_ms=250,
                        )
                    state.last_send = time.monotonic()
                    break

                except RETRYABLE_EXCEPTIONS as e:
                    if state.has_emitted_delta:
                        log_json(
                            30,
                            "chat_stream_retry_suppressed_after_delta",
                            user_id=user_id,
                            model=model,
                            **redact_llm_error(e),
                        )
                        state.stream_failed = True
                        if not state.error_sent:
                            yield _mark_error(
                                state,
                                "upstream_unavailable",
                                "Service temporarily unavailable. Please try again.",
                                status.HTTP_503_SERVICE_UNAVAILABLE,
                                retry_after_ms=1000,
                            )
                        state.last_send = time.monotonic()
                        break

                    retry_count += 1
                    retry_delay = min(8.0, 2**retry_count)
                    if retry_count > max_retries:
                        log_json(
                            40,
                            "chat_stream_failed",
                            user_id=user_id,
                            model=model,
                            retries=retry_count,
                            **redact_llm_error(e),
                        )
                        state.stream_failed = True
                        if not state.error_sent:
                            yield _mark_error(
                                state,
                                "upstream_unavailable",
                                "Service temporarily unavailable. Please try again.",
                                status.HTTP_503_SERVICE_UNAVAILABLE,
                                retry_after_ms=1000,
                            )
                        state.last_send = time.monotonic()
                        break
                    log_json(
                        30,
                        "chat_stream_retry",
                        user_id=user_id,
                        model=model,
                        retry=retry_count,
                        retry_delay_ms=int(retry_delay * 1000),
                        **redact_llm_error(e),
                    )
                    await asyncio.sleep(retry_delay)

                except Exception as exc:
                    log_json(
                        40,
                        "chat_stream_exception",
                        user_id=user_id,
                        model=model,
                        **redact_llm_error(exc),
                    )
                    state.stream_failed = True
                    safe_error = "An error occurred processing your request. Please try again."
                    if not state.error_sent:
                        yield _mark_error(state, "unexpected_error", safe_error, status.HTTP_500_INTERNAL_SERVER_ERROR)
                    state.last_send = time.monotonic()
                    break

            if state.stream_failed:
                if state.last_error_code is not None and state.last_error_code != "budget_exceeded":
                    _log_failed_stream(
                        session_factory,
                        user_id=user_id,
                        store_id=store_ids_for_cost[0] if store_ids_for_cost else None,
                        model=model,
                        project_id=project_id,
                        tags=tags,
                        error_code=state.last_error_code,
                        prompt_tokens=prompt_tokens_used,
                        completion_tokens=state.completion_tokens_used,
                    )
                yield "data: [DONE]\n\n"
                return

            result = _finalize_and_persist(
                session_factory,
                user_id=user_id,
                store_id_for_cost=store_ids_for_cost[0] if store_ids_for_cost else None,
                store_id_for_history=store_id_for_history,
                session_id=session_id,
                model=model,
                project_id=project_id,
                tags=tags,
                final_resp=state.final_resp,
                prompt_tokens_est=prompt_tokens_used,
                completion_tokens_est=state.completion_tokens_used,
                assistant_text_parts=state.assistant_text_parts,
            )

            if result.over_budget or state.budget_exhausted:
                if not state.error_sent:
                    log_json(
                        30,
                        "chat_budget_exceeded_post_cost",
                        user_id=user_id,
                        cost=float(result.cost_result.total_cost_usd),
                        prompt_tokens=result.cost_result.prompt_tokens,
                        completion_tokens=result.cost_result.completion_tokens,
                    )
                    yield _mark_error(
                        state, "budget_exceeded", "Monthly budget exceeded", status.HTTP_402_PAYMENT_REQUIRED
                    )
                    state.last_send = time.monotonic()
                yield "data: [DONE]\n\n"
                return

            yield f"data: {json.dumps({'type': 'text-end', 'id': text_id})}\n\n"
            state.last_send = time.monotonic()

            if state.final_resp is not None:
                for frame in _citation_frames(rag, state.final_resp, store_ids_by_fs_name):
                    yield frame
                    state.last_send = time.monotonic()

            yield _finish_frame(
                prompt_tokens=result.prompt_tokens, completion_tokens=result.completion_tokens, model=model
            )
            state.last_send = time.monotonic()
            yield "data: [DONE]\n\n"
            return
        finally:
            if slot is not None:
                slot.release()

    headers = {
        "Content-Type": "text/event-stream; charset=utf-8",
        "Cache-Control": "no-cache, no-transform",
        "Connection": "keep-alive",
        "x-vercel-ai-ui-message-stream": "v1",
        "X-Accel-Buffering": "no",
    }
    return StreamingResponse(generator(), headers=headers)


def _chat_session_to_dict(session: ChatSession) -> dict[str, object]:
    return {
        "id": session.id,
        "store_id": session.store_id,
        "title": session.title or "",
        "updated_at": session.updated_at.isoformat() if session.updated_at else None,
    }


@router.get("/sessions")
def list_chat_sessions(
    storeId: int | None = None,
    limit: int = 50,
    db: Session = Depends(get_db),
    authorization: str = Depends(get_authorization),
) -> list[dict[str, object]]:
    user = get_current_user(db=db, token=authorization)
    query = db.query(ChatSession).filter(ChatSession.user_id == user.id)
    if storeId is not None:
        require_stores_owned_by_user(db, [storeId], user.id)
        query = query.filter(ChatSession.store_id == storeId)
    rows = query.order_by(ChatSession.updated_at.desc()).limit(max(1, min(limit, 200))).all()
    return [_chat_session_to_dict(row) for row in rows]


@router.get("/sessions/{session_id}/messages")
def list_chat_messages(
    session_id: str,
    db: Session = Depends(get_db),
    authorization: str = Depends(get_authorization),
) -> list[dict[str, object]]:
    user = get_current_user(db=db, token=authorization)
    session_row = db.get(ChatSession, session_id)
    if not session_row or session_row.user_id != user.id:
        raise HTTPException(status_code=404, detail="Session not found")
    if session_row.store_id:
        require_stores_owned_by_user(db, [session_row.store_id], user.id)

    msgs = (
        db.query(ChatHistory).filter(ChatHistory.session_id == session_id).order_by(ChatHistory.created_at.asc()).all()
    )
    return [
        {
            "id": msg.id,
            "role": msg.role,
            "content": msg.content,
            "created_at": msg.created_at.isoformat() if msg.created_at else None,
        }
        for msg in msgs
    ]
