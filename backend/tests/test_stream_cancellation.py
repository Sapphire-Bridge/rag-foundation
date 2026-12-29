# SPDX-License-Identifier: Apache-2.0
"""
Cancellation and capacity of the chat stream.

A synchronous SDK call cannot be interrupted. A cancelled request must therefore end
immediately, while its concurrency slot stays taken until the producer thread is gone.
The tests force the critical interleavings by holding the event loop, not by sleeping.
"""

from __future__ import annotations

import asyncio
import itertools
import json
import threading
import time
from types import SimpleNamespace
from typing import Any, AsyncGenerator, Awaitable, Callable, Iterator, cast

import pytest
from fastapi import Request
from sqlalchemy.orm import Session

from app.auth import create_access_token
from app.models import ChatHistory, QueryLog, Store, User
from app.routes import chat as chat_routes
from app.services.gemini_rag import MockGeminiRag

WAIT_S = 5.0
# Every test gets its own user, so the in-memory rate limiter does not leak between tests.
_user_ids = itertools.count(9000)


class _PolledRequest:
    """Request double that counts how often the stream asked for a disconnect."""

    def __init__(self) -> None:
        self.polls = 0

    async def is_disconnected(self) -> bool:
        await asyncio.sleep(0)
        self.polls += 1
        return False


def _chunk(text: str) -> Any:
    return SimpleNamespace(text=text, candidates=None)


def _pump(req: Any, stream: Callable[[], Iterator[Any]], **kwargs: Any) -> AsyncGenerator[tuple[str, Any], None]:
    return chat_routes._pump_gemini_stream(
        cast(Request, req),
        SimpleNamespace(ask_stream=lambda **_kwargs: stream()),
        contents=[],
        system=None,
        fs_names=[],
        metadata_filter=None,
        model="gemini-2.5-flash",
        keepalive_interval=None,
        state=chat_routes._StreamState(last_send=time.monotonic()),
        **kwargs,
    )


async def _aclose(pump: AsyncGenerator[Any, None]) -> None:
    await pump.aclose()


def _cancel_after_turns(task: "asyncio.Task[Any]", turns: int) -> list[bool]:
    """
    Cancel `turns` loop turns after the wake-ups that are already queued.

    Returns the list that will hold what `cancel()` answered. A task that accepted the
    request must end cancelled; one that had already finished answers False.
    """
    loop = asyncio.get_running_loop()
    accepted: list[bool] = []

    def cancel() -> None:
        accepted.append(task.cancel())

    if turns == 1:
        loop.call_soon(cancel)
    else:
        loop.call_soon(loop.call_soon, cancel)
    return accepted


async def _cancel_while_first_chunk_wakes_consumer(
    start: Callable[[Any, Callable[[], Iterator[Any]]], Awaitable[None]], *, polls_before_wait: int, turns: int
) -> "asyncio.Task[Any]":
    go, first_chunk_queued = threading.Event(), threading.Event()

    def stream() -> Iterator[Any]:
        assert go.wait(WAIT_S)
        yield _chunk("1")
        first_chunk_queued.set()
        yield _chunk("2")
        yield _chunk("3")

    req = _PolledRequest()
    task = asyncio.ensure_future(start(req, stream))
    while req.polls < polls_before_wait:
        await asyncio.sleep(0)
    await asyncio.sleep(0)  # the consumer now waits for data

    # Hold the loop until the producer has queued its wake-up, then cancel.
    go.set()
    assert first_chunk_queued.wait(WAIT_S)
    accepted = _cancel_after_turns(cast("asyncio.Task[Any]", task), turns)
    await asyncio.wait([task], timeout=WAIT_S)
    assert accepted == [True]
    return cast("asyncio.Task[Any]", task)


@pytest.mark.parametrize("turns", [1, 2])
@pytest.mark.parametrize("_attempt", range(20))
def test_cancel_during_wakeup_is_not_swallowed(_attempt: int, turns: int):
    seen: list[str] = []

    async def consume(req: Any, stream: Callable[[], Iterator[Any]]) -> None:
        async for _kind, data in _pump(req, stream):
            seen.append(data.text)

    task = asyncio.run(_cancel_while_first_chunk_wakes_consumer(consume, polls_before_wait=2, turns=turns))

    assert task.cancelled(), f"cancellation was swallowed after {seen}"
    assert seen in ([], ["1"])


@pytest.mark.parametrize("turns", [1, 2])
@pytest.mark.parametrize("_attempt", range(20))
def test_cancel_during_aclose_is_not_swallowed(_attempt: int, turns: int):
    async def scenario() -> tuple["asyncio.Task[Any]", bool]:
        release = threading.Event()
        producers: list[threading.Thread] = []

        def stream() -> Iterator[Any]:
            producers.append(threading.current_thread())
            yield _chunk("1")
            release.wait(WAIT_S)

        pump = _pump(_PolledRequest(), stream)
        assert (await anext(pump))[1].text == "1"
        closing: asyncio.Task[Any] = asyncio.create_task(_aclose(pump))
        for _ in range(3):
            await asyncio.sleep(0)  # aclose() now waits for the producer
        assert not closing.done()

        # Hold the loop until the producer has ended and queued its "done" signal.
        release.set()
        producers[0].join(WAIT_S)
        assert not producers[0].is_alive()
        accepted = _cancel_after_turns(closing, turns)
        await asyncio.wait([closing], timeout=WAIT_S)
        await asyncio.sleep(0)
        return closing, accepted[0]

    closing, accepted = asyncio.run(scenario())
    if turns == 1:
        assert accepted, "the cancellation must hit aclose() while it waits"
    assert closing.cancelled() == accepted, "cancellation of aclose() was swallowed"


def _loop_factories() -> list[Any]:
    factories: list[Any] = [pytest.param(asyncio.new_event_loop, id="asyncio")]
    try:
        import uvloop
    except ImportError:  # pragma: no cover - optional on Windows
        return factories
    return [*factories, pytest.param(uvloop.new_event_loop, id="uvloop")]


def _token_for_user_with_store(db: Session) -> str:
    user_id = next(_user_ids)
    db.add(User(id=user_id, email="stream@example.com", hashed_password="", is_active=True, email_verified=True))
    db.commit()
    db.add(Store(id=1, user_id=user_id, display_name="Store", fs_name="fileSearchStores/one"))
    db.commit()
    return create_access_token(user_id=user_id)


@pytest.mark.parametrize("turns", [1, 2])
def test_cancelled_route_stream_persists_no_success(session_factory, db_session, monkeypatch, turns):
    token = _token_for_user_with_store(db_session)
    frames: list[str] = []

    async def consume(req: Any, stream: Callable[[], Iterator[Any]]) -> None:
        rag = SimpleNamespace(ask_stream=lambda **_kwargs: stream(), new_stream_ids=lambda: ("m", "t"))
        monkeypatch.setattr(chat_routes, "get_rag_client", lambda: rag)
        response = await chat_routes.chat_stream(
            req,
            chat_routes.ChatRequest(question="q", storeIds=[1], messages=[]),
            authorization=token,
            session_factory=session_factory,
        )
        async for part in response.body_iterator:
            data = str(part).removeprefix("data: ").strip()
            frames.append(data if data == "[DONE]" else json.loads(data)["type"])

    # The route polls once itself before the pump polls twice.
    task = asyncio.run(_cancel_while_first_chunk_wakes_consumer(consume, polls_before_wait=3, turns=turns))

    assert task.cancelled(), f"cancellation was swallowed after {frames}"
    assert frames in (["start", "text-start"], ["start", "text-start", "text-delta"])
    assert db_session.query(ChatHistory).filter_by(role="assistant").count() == 0
    assert db_session.query(QueryLog).count() == 0


@pytest.mark.parametrize("loop_factory", _loop_factories())
@pytest.mark.parametrize("delay", ["at_once", "same_turn", "next_turn"])
@pytest.mark.parametrize("poll", range(1, 8))
def test_cancel_during_any_real_disconnect_poll_is_not_swallowed(
    session_factory, db_session, monkeypatch, loop_factory, poll, delay
):
    """Starlette cancels its own wait in is_disconnected(), which must not absorb a cancellation from outside."""
    token = _token_for_user_with_store(db_session)
    frames: list[str] = []
    accepted: list[bool] = []
    free_slots: list[int] = []

    def stream(**_kwargs: Any) -> Iterator[Any]:
        yield from (_chunk("1"), _chunk("2"), _chunk("3"))

    rag = SimpleNamespace(ask_stream=stream, new_stream_ids=lambda: ("m", "t"))
    monkeypatch.setattr(chat_routes, "get_rag_client", lambda: rag)

    async def scenario() -> "asyncio.Task[None]":
        loop = asyncio.get_running_loop()
        semaphore = asyncio.Semaphore(1)
        monkeypatch.setattr(chat_routes, "_stream_semaphore", semaphore)
        polls = itertools.count(1)

        def cancel() -> None:
            accepted.append(task.cancel())

        async def receive() -> dict[str, Any]:
            if next(polls) == poll:
                {
                    "at_once": cancel,
                    "same_turn": lambda: loop.call_soon(cancel),
                    "next_turn": lambda: loop.call_soon(loop.call_soon, cancel),
                }[delay]()
            await asyncio.Event().wait()
            raise AssertionError("unreachable")

        async def consume() -> None:
            response = await chat_routes.chat_stream(
                Request({"type": "http", "method": "POST", "path": "/api/chat", "headers": []}, receive),
                chat_routes.ChatRequest(question="q", storeIds=[1], messages=[]),
                authorization=token,
                session_factory=session_factory,
            )
            async for part in response.body_iterator:
                data = str(part).removeprefix("data: ").strip()
                frames.append(data if data == "[DONE]" else json.loads(data)["type"])

        task = asyncio.create_task(consume())
        await asyncio.wait([task], timeout=WAIT_S)
        async with asyncio.timeout(WAIT_S):
            while semaphore.locked():
                await asyncio.sleep(0)
        free_slots.append(semaphore._value)
        return task

    with asyncio.Runner(loop_factory=loop_factory) as loop_runner:
        task = loop_runner.run(scenario())

    assert accepted == [True]
    assert task.cancelled(), f"cancellation was swallowed after {frames}"
    assert "finish" not in frames
    assert free_slots == [1]
    assert db_session.query(ChatHistory).filter_by(role="assistant").count() == 0
    assert db_session.query(QueryLog).count() == 0


@pytest.mark.parametrize("turns", [1, 2])
def test_cancel_while_waiting_for_a_slot_gives_it_back(session_factory, db_session, monkeypatch, turns):
    """The slot becomes free just before (1) or one turn before (2) the request is cancelled."""
    token = _token_for_user_with_store(db_session)
    started: list[bool] = []

    def stream(**_kwargs: Any) -> Iterator[Any]:
        started.append(True)
        yield _chunk("1")

    rag = SimpleNamespace(ask_stream=stream, new_stream_ids=lambda: ("m", "t"))
    monkeypatch.setattr(chat_routes, "get_rag_client", lambda: rag)

    async def scenario() -> tuple["asyncio.Task[Any]", int]:
        semaphore = asyncio.Semaphore(1)
        monkeypatch.setattr(chat_routes, "_stream_semaphore", semaphore)
        await semaphore.acquire()

        async def consume() -> None:
            response = await chat_routes.chat_stream(
                cast(Request, _PolledRequest()),
                chat_routes.ChatRequest(question="q", storeIds=[1], messages=[]),
                authorization=token,
                session_factory=session_factory,
            )
            async for _part in response.body_iterator:
                pass

        task = asyncio.create_task(consume())
        for _ in range(5):
            await asyncio.sleep(0)
        semaphore.release()
        accepted = _cancel_after_turns(task, turns)
        await asyncio.wait([task], timeout=WAIT_S)
        assert accepted == [True]
        async with asyncio.timeout(WAIT_S):
            while semaphore.locked():
                await asyncio.sleep(0)
        return task, semaphore._value

    task, free_slots = asyncio.run(scenario())

    assert task.cancelled()
    if turns == 1:
        assert started == []
    assert free_slots == 1


class _Producers:
    """Blocking fake provider that records how many of its calls run at the same time."""

    def __init__(self) -> None:
        self.release = threading.Event()
        self.threads: list[threading.Thread] = []
        self.max_alive = 0

    def stream(self, on_start: Callable[[], None]) -> Iterator[Any]:
        self.threads.append(threading.current_thread())
        self.max_alive = max(self.max_alive, self.alive())
        on_start()
        self.release.wait(WAIT_S)
        yield _chunk("late")

    def alive(self) -> int:
        return sum(thread.is_alive() for thread in self.threads)


def _chat_scope(token: str, body: bytes) -> dict[str, Any]:
    return {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": "/api/chat",
        "raw_path": b"/api/chat",
        "root_path": "",
        "query_string": b"",
        "server": ("127.0.0.1", 8000),
        "client": ("127.0.0.1", 8080),
        "headers": [
            (b"host", b"localhost"),
            (b"content-type", b"application/json"),
            (b"content-length", str(len(body)).encode()),
            (b"x-requested-with", b"XMLHttpRequest"),
            (b"authorization", f"Bearer {token}".encode()),
        ],
    }


async def _request(app: Any, token: str, disconnected: asyncio.Event) -> str:
    """Send one chat request through the whole ASGI app; the client leaves on `disconnected`."""
    body = json.dumps({"question": "q", "storeIds": [1]}).encode()
    messages = [{"type": "http.request", "body": body, "more_body": False}]
    received: list[bytes] = []

    async def receive() -> dict[str, Any]:
        if messages:
            return messages.pop()
        await disconnected.wait()
        return {"type": "http.disconnect"}

    async def send(message: dict[str, Any]) -> None:
        received.append(message.get("body", b""))

    await app(_chat_scope(token, body), receive, send)
    return b"".join(received).decode()


@pytest.mark.parametrize("loop_factory", _loop_factories())
@pytest.mark.parametrize("slot_frees_in_time", [True, False])
def test_disconnected_request_keeps_slot_until_producer_ends(
    app, db_session, monkeypatch, loop_factory, slot_frees_in_time
):
    token = _token_for_user_with_store(db_session)
    producers = _Producers()
    monkeypatch.setattr(chat_routes, "_SLOT_WAIT_S", WAIT_S if slot_frees_in_time else 0.05, raising=False)

    async def scenario() -> None:
        loop = asyncio.get_running_loop()
        semaphore = asyncio.Semaphore(1)
        monkeypatch.setattr(chat_routes, "_stream_semaphore", semaphore)
        first_gone, second_gone = asyncio.Event(), asyncio.Event()
        leave = iter([first_gone, second_gone])

        def leave_now(gone: asyncio.Event) -> None:
            loop.call_soon_threadsafe(gone.set)

        def ask_stream(_self: Any, **_kwargs: Any) -> Iterator[Any]:
            return producers.stream(lambda: leave_now(next(leave)))

        monkeypatch.setattr(MockGeminiRag, "ask_stream", ask_stream)
        baseline = asyncio.all_tasks()

        await asyncio.wait_for(_request(app, token, first_gone), WAIT_S)
        assert producers.alive() == 1, "the provider call is still blocked"
        assert semaphore.locked(), "slot was freed while its producer is alive"

        second = asyncio.create_task(_request(app, token, second_gone))
        if slot_frees_in_time:
            await asyncio.wait([second], timeout=0.05)
            assert len(producers.threads) == 1, "second producer started without a free slot"
            producers.release.set()
            await asyncio.wait_for(second, WAIT_S)
            assert len(producers.threads) == 2
        else:
            body = await asyncio.wait_for(second, WAIT_S)
            assert "stream_capacity_exceeded" in body
            assert len(producers.threads) == 1
            producers.release.set()

        for thread in producers.threads:
            await asyncio.to_thread(thread.join, WAIT_S)
        async with asyncio.timeout(WAIT_S):
            while semaphore.locked() or asyncio.all_tasks() - baseline:
                await asyncio.sleep(0)
        assert producers.alive() == 0
        assert producers.max_alive == 1
        assert semaphore._value == 1, "capacity must come back exactly once"

    try:
        with asyncio.Runner(loop_factory=loop_factory) as runner:
            runner.run(scenario())
    finally:
        producers.release.set()
    assert db_session.query(ChatHistory).filter_by(role="assistant").count() == 0


def test_overlong_producer_is_reported_and_keeps_slot(monkeypatch, caplog):
    """A provider call that outlives the grace period is visible and still counted."""
    monkeypatch.setattr(chat_routes, "_PRODUCER_EXIT_GRACE_S", 0.02)
    release = threading.Event()

    def stream() -> Iterator[Any]:
        yield _chunk("1")
        release.wait(WAIT_S)

    async def scenario() -> None:
        semaphore = asyncio.Semaphore(1)
        await semaphore.acquire()
        slot = chat_routes._StreamSlot(semaphore)
        pump = _pump(_PolledRequest(), stream, slot=slot)
        await anext(pump)
        await pump.aclose()
        slot.release()  # the request itself is finished
        assert semaphore.locked()
        assert "Stream thread still running after cancel" in caplog.text
        release.set()
        async with asyncio.timeout(WAIT_S):
            while semaphore.locked():
                await asyncio.sleep(0)
        assert semaphore._value == 1

    try:
        asyncio.run(scenario())
    finally:
        release.set()


def test_slot_is_back_when_the_loop_closes_right_after_the_stream():
    def stream() -> Iterator[Any]:
        yield _chunk("1")

    async def scenario(semaphore: asyncio.Semaphore) -> None:
        await semaphore.acquire()
        slot = chat_routes._StreamSlot(semaphore)
        async for _event in _pump(_PolledRequest(), stream, slot=slot):
            pass
        slot.release()

    lost = 0
    for _ in range(200):
        semaphore = asyncio.Semaphore(1)
        asyncio.run(scenario(semaphore))
        lost += semaphore._value != 1
    assert lost == 0


def test_provider_error_after_loop_closed_is_contained(monkeypatch):
    release = threading.Event()
    uncaught: list[Any] = []
    producers: list[threading.Thread] = []
    monkeypatch.setattr(threading, "excepthook", uncaught.append)
    semaphore = asyncio.Semaphore(1)

    def stream() -> Iterator[Any]:
        producers.append(threading.current_thread())
        yield _chunk("1")
        release.wait(WAIT_S)
        raise TimeoutError("late upstream error")

    async def scenario() -> None:
        await semaphore.acquire()
        slot = chat_routes._StreamSlot(semaphore)
        pump = _pump(_PolledRequest(), stream, slot=slot)
        await anext(pump)
        closing = asyncio.create_task(_aclose(pump))
        await asyncio.sleep(0)
        closing.cancel()
        await asyncio.wait([closing])
        slot.release()

    asyncio.run(scenario())
    assert producers[0].is_alive() and semaphore.locked()
    release.set()
    producers[0].join(WAIT_S)

    assert not producers[0].is_alive()
    assert uncaught == []
    assert semaphore._value == 1
