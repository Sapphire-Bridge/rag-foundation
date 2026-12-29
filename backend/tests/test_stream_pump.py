# SPDX-License-Identifier: Apache-2.0
"""
Contract of the stream pump: wake-up signals, bounded queue and hand-over of the last chunk.

Polling and grace periods are set far beyond the test timeout where a signal is under
test, so a missing signal fails the test instead of being hidden by the next poll.
"""

from __future__ import annotations

import asyncio
import itertools
import json
import queue
import threading
import time
from types import SimpleNamespace
from typing import Any, AsyncGenerator, Callable, Iterator, cast

import pytest
from fastapi import Request

from app.auth import create_access_token
from app.models import ChatHistory, Store, User
from app.routes import chat as chat_routes

WAIT_S = 5.0
NEVER_S = 60.0
_user_ids = itertools.count(9500)


class _Request:
    def __init__(self, disconnect_on_poll: int | None = None, on_poll: Callable[[int], None] | None = None) -> None:
        self.polls = 0
        self._disconnect_on_poll = disconnect_on_poll
        self._on_poll = on_poll

    async def is_disconnected(self) -> bool:
        await asyncio.sleep(0)
        self.polls += 1
        if self._on_poll:
            self._on_poll(self.polls)
        return self.polls == self._disconnect_on_poll


def _chunk(value: Any) -> Any:
    return SimpleNamespace(text=str(value), candidates=None)


def _pump(
    stream: Callable[[], Iterator[Any]],
    req: _Request | None = None,
    state: Any = None,
    keepalive_interval: float | None = None,
    slot: Any = None,
) -> AsyncGenerator[tuple[str, Any], None]:
    return chat_routes._pump_gemini_stream(
        cast(Request, req or _Request()),
        SimpleNamespace(ask_stream=lambda **_kwargs: stream()),
        contents=[],
        system=None,
        fs_names=[],
        metadata_filter=None,
        model="gemini-2.5-flash",
        keepalive_interval=keepalive_interval,
        state=state or chat_routes._StreamState(last_send=time.monotonic()),
        slot=slot,
    )


async def _wait_for_thread_event(event: threading.Event) -> None:
    assert await asyncio.to_thread(event.wait, WAIT_S)


@pytest.mark.parametrize("ending", ["chunk", "end", "error"])
def test_producer_wakes_waiting_consumer_before_next_poll(monkeypatch, ending):
    monkeypatch.setattr(chat_routes, "_PUMP_POLL_S", NEVER_S)
    go = threading.Event()
    hold = threading.Event()

    def stream() -> Iterator[Any]:
        assert go.wait(WAIT_S)
        if ending == "error":
            raise TimeoutError("upstream")
        if ending == "chunk":
            yield _chunk("1")
            hold.wait(WAIT_S)  # nothing but the chunk's own signal can wake the consumer

    async def scenario() -> Any:
        req = _Request()
        pump = _pump(stream, req)
        first = asyncio.ensure_future(anext(pump, None))
        while req.polls < 2:
            await asyncio.sleep(0)
        await asyncio.sleep(0)
        assert not first.done()
        go.set()
        try:
            async with asyncio.timeout(WAIT_S / 2):
                return await first
        finally:
            hold.set()
            await pump.aclose()

    if ending == "error":
        with pytest.raises(TimeoutError, match="upstream"):
            asyncio.run(scenario())
    else:
        event = asyncio.run(scenario())
        assert (event[1].text if event else None) == ("1" if ending == "chunk" else None)


def test_close_returns_as_soon_as_producer_has_ended(monkeypatch):
    monkeypatch.setattr(chat_routes, "_PRODUCER_EXIT_GRACE_S", NEVER_S)
    release = threading.Event()
    producers: list[threading.Thread] = []

    def stream() -> Iterator[Any]:
        producers.append(threading.current_thread())
        yield _chunk("1")
        release.wait(WAIT_S)

    async def close(pump: AsyncGenerator[Any, None]) -> None:
        await pump.aclose()

    async def scenario() -> None:
        pump = _pump(stream)
        await anext(pump)
        closing = asyncio.create_task(close(pump))
        for _ in range(5):
            await asyncio.sleep(0)
        assert not closing.done(), "close must wait for a producer that is about to end"
        release.set()
        async with asyncio.timeout(WAIT_S / 2):
            await closing

    asyncio.run(scenario())
    producers[0].join(WAIT_S)
    assert not producers[0].is_alive()


async def _read_with_pause(
    pump: AsyncGenerator[tuple[str, Any], None], first_read: threading.Event, ended: threading.Event
) -> tuple[list[str], Exception | None]:
    """Take one chunk, stop reading until the producer has ended, then read the rest."""
    seen = [(await anext(pump))[1].text]
    first_read.set()
    await _wait_for_thread_event(ended)
    try:
        async for _kind, data in pump:
            seen.append(data.text)
    except Exception as exc:
        return seen, exc
    return seen, None


@pytest.mark.parametrize(
    ("offered", "provider_error", "expected_error"),
    [
        (21, False, None),
        (21, True, TimeoutError),
        (22, False, chat_routes.StreamBackpressureError),
        (22, True, chat_routes.StreamBackpressureError),
    ],
)
def test_full_queue_keeps_order_and_reports_the_error_last(offered, provider_error, expected_error):
    first_read, ended = threading.Event(), threading.Event()
    last_offer: list[float] = []

    def stream() -> Iterator[Any]:
        try:
            for i in range(offered):
                if i == 1:
                    assert first_read.wait(WAIT_S)
                last_offer[:] = [time.monotonic()]
                yield _chunk(i)
            if provider_error:
                raise TimeoutError("upstream")
        finally:
            last_offer.append(time.monotonic())
            ended.set()

    seen, error = asyncio.run(_read_with_pause(_pump(stream), first_read, ended))

    assert seen == [str(i) for i in range(21)]
    assert type(error) is (expected_error or type(None))
    if offered == 22:
        offered_at, gave_up_at = last_offer
        assert gave_up_at - offered_at >= 0.09, "the reader must get its grace period first"


def test_route_reports_backpressure_without_finish(session_factory, db_session, monkeypatch):
    user_id = next(_user_ids)
    db_session.add(User(id=user_id, email="slow@example.com", hashed_password="", is_active=True, email_verified=True))
    db_session.commit()
    db_session.add(Store(id=1, user_id=user_id, display_name="Store", fs_name="fileSearchStores/one"))
    db_session.commit()
    ended, first_read = threading.Event(), threading.Event()

    def stream(**_kwargs: Any) -> Iterator[Any]:
        try:
            for i in range(30):
                if i == 1:
                    assert first_read.wait(WAIT_S)
                yield _chunk(i)
        finally:
            ended.set()

    rag = SimpleNamespace(ask_stream=stream, new_stream_ids=lambda: ("m", "t"))
    monkeypatch.setattr(chat_routes, "get_rag_client", lambda: rag)

    async def scenario() -> list[Any]:
        response = await chat_routes.chat_stream(
            cast(Request, _Request()),
            chat_routes.ChatRequest(question="q", storeIds=[1], messages=[]),
            authorization=create_access_token(user_id=user_id),
            session_factory=session_factory,
        )
        frames: list[Any] = []
        async for part in response.body_iterator:
            data = str(part).removeprefix("data: ").strip()
            frames.append(data if data == "[DONE]" else json.loads(data))
            if len(frames) == 3:  # start, text-start, first delta: now the client stalls
                first_read.set()
                await _wait_for_thread_event(ended)
        return frames

    frames = asyncio.run(scenario())

    assert [f["delta"] for f in frames[2:-2]] == [str(i) for i in range(21)]
    assert (frames[-2]["type"], frames[-2]["code"], frames[-2]["status"]) == ("error", "stream_backpressure", 503)
    assert frames[-1] == "[DONE]"
    assert not any(isinstance(f, dict) and f["type"] == "finish" for f in frames)
    assert db_session.query(ChatHistory).filter_by(role="assistant").count() == 0


def test_producer_that_cannot_start_gives_its_slot_back(monkeypatch):
    def refuse(_thread: threading.Thread) -> None:
        raise RuntimeError("can't start new thread")

    async def scenario() -> int:
        semaphore = asyncio.Semaphore(1)
        await semaphore.acquire()
        slot = chat_routes._StreamSlot(semaphore)
        with monkeypatch.context() as patch:
            patch.setattr(threading.Thread, "start", refuse)
            with pytest.raises(RuntimeError, match="can't start new thread"):
                await anext(_pump(lambda: iter(()), slot=slot))
        slot.release()  # the request itself is finished
        return semaphore._value

    assert asyncio.run(scenario()) == 1


def test_raw_stream_ends_every_event_with_a_blank_line(session_factory, db_session, monkeypatch):
    """Without the blank line a client has to treat the last event as cut off."""
    user_id = next(_user_ids)
    db_session.add(User(id=user_id, email="raw@example.com", hashed_password="", is_active=True, email_verified=True))
    db_session.commit()
    db_session.add(Store(id=1, user_id=user_id, display_name="Store", fs_name="fileSearchStores/one"))
    db_session.commit()
    rag = SimpleNamespace(ask_stream=lambda **_kwargs: iter([_chunk("1")]), new_stream_ids=lambda: ("m", "t"))
    monkeypatch.setattr(chat_routes, "get_rag_client", lambda: rag)

    async def scenario() -> list[str]:
        response = await chat_routes.chat_stream(
            cast(Request, _Request()),
            chat_routes.ChatRequest(question="q", storeIds=[1], messages=[]),
            authorization=create_access_token(user_id=user_id),
            session_factory=session_factory,
        )
        return [str(part) async for part in response.body_iterator]

    parts = asyncio.run(scenario())

    assert parts[-1] == "data: [DONE]\n\n"
    assert json.loads(parts[-2].removeprefix("data: "))["type"] == "finish"
    assert all(part.endswith("\n\n") and part.count("\n\n") == 1 for part in parts)


@pytest.mark.parametrize("point", ["poll", "before_liveness_check", "after_liveness_check", "after_empty_read"])
def test_last_chunk_survives_producer_ending_at_any_point(monkeypatch, point):
    """Let the producer deliver its only chunk and end exactly between two consumer steps."""
    monkeypatch.setattr(chat_routes, "_PUMP_POLL_S", NEVER_S)
    go = threading.Event()
    producers: list[threading.Thread] = []
    reached: list[str] = []

    def finish_producer(at: str) -> None:
        if at == point and not reached and producers:
            reached.append(at)
            go.set()
            producers[0].join(WAIT_S)
            assert not original_is_alive(producers[0])

    original_is_alive = threading.Thread.is_alive

    def is_alive(thread: threading.Thread) -> bool:
        if thread not in producers:
            return original_is_alive(thread)
        finish_producer("before_liveness_check")
        alive = original_is_alive(thread)
        finish_producer("after_liveness_check")
        return alive

    class HookedQueue(queue.Queue):
        def get_nowait(self) -> Any:
            try:
                return super().get_nowait()
            except queue.Empty:
                finish_producer("after_empty_read")
                raise

    def stream() -> Iterator[Any]:
        producers.append(threading.current_thread())
        started.set()
        assert go.wait(WAIT_S)
        yield _chunk("final")

    started = threading.Event()
    monkeypatch.setattr(threading.Thread, "is_alive", is_alive)
    monkeypatch.setattr(chat_routes.queue, "Queue", HookedQueue)

    def on_poll(_poll: int) -> None:
        assert started.wait(WAIT_S)
        finish_producer("poll")

    async def scenario() -> list[tuple[str, str]]:
        async with asyncio.timeout(WAIT_S):
            return [(kind, data.text) async for kind, data in _pump(stream, _Request(on_poll=on_poll))]

    assert asyncio.run(scenario()) == [("chunk", "final")]
    assert reached == [point]


@pytest.mark.parametrize("poll", [1, 2, 3])
def test_explicit_disconnect_ends_the_stream(poll):
    release = threading.Event()

    def stream() -> Iterator[Any]:
        release.wait(WAIT_S)
        yield _chunk("too late")

    def on_poll(current: int) -> None:
        if current == poll:
            release.set()

    state = chat_routes._StreamState(last_send=time.monotonic())

    async def scenario() -> list[tuple[str, Any]]:
        request = _Request(disconnect_on_poll=poll, on_poll=on_poll)
        return [event async for event in _pump(stream, request, state)]

    assert asyncio.run(scenario()) == [("disconnect", None)]
    assert state.stream_failed is True


@pytest.mark.parametrize(("silent_for", "expected"), [(11.0, ["keepalive", "chunk"]), (0.0, ["chunk"])])
def test_due_keepalive_is_sent_while_waiting(monkeypatch, silent_for, expected):
    monkeypatch.setattr(chat_routes, "_PUMP_POLL_S", NEVER_S)
    go = threading.Event()

    def stream() -> Iterator[Any]:
        assert go.wait(WAIT_S)
        yield _chunk("1")

    async def scenario() -> list[str]:
        state = chat_routes._StreamState(last_send=time.monotonic() - silent_for)
        request = _Request(on_poll=lambda poll: go.set() if poll == 3 or not silent_for else None)
        async with asyncio.timeout(WAIT_S):
            kinds = []
            async for kind, data in _pump(stream, request, state, keepalive_interval=10.0):
                kinds.append(kind)
                if kind == "keepalive":
                    state.last_send = data
                    go.set()
            return kinds

    assert asyncio.run(scenario()) == expected
