# SPDX-License-Identifier: Apache-2.0
"""
The Gemini SDK stream is synchronous and runs in a thread. Waiting for it must not
block the event loop, or one slow answer stalls every other request in the process.
"""

from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace
from typing import Any, Awaitable, Callable, Iterator, cast

import pytest
from fastapi import Request

from app.routes import chat as chat_routes

# Blocking on the producer thread stalls the loop for 0.5 s or more in these scenarios.
MAX_LOOP_LAG_S = 0.3


class _FakeRequest:
    def __init__(self, disconnect_after: float | None = None) -> None:
        self._deadline = None if disconnect_after is None else time.monotonic() + disconnect_after

    async def is_disconnected(self) -> bool:
        await asyncio.sleep(0)  # like Starlette, hand control back to the loop
        return self._deadline is not None and time.monotonic() >= self._deadline


def _rag(stream: Callable[[], Iterator[Any]]) -> Any:
    return SimpleNamespace(ask_stream=lambda **_kwargs: stream())


def _chunk(text: str) -> Any:
    return SimpleNamespace(text=text, candidates=None)


async def _collect(rag: Any, req: Any = None, keepalive_interval: float | None = None) -> list[tuple[str, Any]]:
    state = chat_routes._StreamState(last_send=time.monotonic())
    return [
        event
        async for event in chat_routes._pump_gemini_stream(
            cast(Request, req or _FakeRequest()),
            rag,
            contents=[],
            system=None,
            fs_names=[],
            metadata_filter=None,
            model="gemini-2.5-flash",
            keepalive_interval=keepalive_interval,
            state=state,
        )
    ]


async def _max_loop_lag(start_work: Callable[[], Awaitable[Any]]) -> tuple[Any, float]:
    """Run the work next to an already ticking task; return its result and the longest stall."""
    worst = 0.0

    async def ticker() -> None:
        nonlocal worst
        while True:
            started = time.perf_counter()
            await asyncio.sleep(0.01)
            worst = max(worst, time.perf_counter() - started - 0.01)

    task = asyncio.create_task(ticker())
    await asyncio.sleep(0.02)
    result = await start_work()
    await asyncio.sleep(0.02)
    task.cancel()
    return result, worst


def test_waiting_streams_do_not_block_event_loop():
    def slow_first_token() -> Iterator[Any]:
        time.sleep(0.5)
        yield _chunk("hi")

    async def scenario() -> tuple[Any, float]:
        return await _max_loop_lag(lambda: asyncio.gather(*[_collect(_rag(slow_first_token)) for _ in range(20)]))

    results, lag = asyncio.run(scenario())

    assert [[kind for kind, _ in events] for events in results] == [["chunk"]] * 20
    assert lag < MAX_LOOP_LAG_S, f"event loop stalled for {lag:.2f}s"


def test_disconnect_while_upstream_is_silent_does_not_block_event_loop():
    def silent() -> Iterator[Any]:
        time.sleep(0.8)
        yield _chunk("too late")

    async def scenario() -> tuple[Any, float]:
        return await _max_loop_lag(lambda: _collect(_rag(silent), _FakeRequest(disconnect_after=0.05)))

    events, lag = asyncio.run(scenario())

    assert events == [("disconnect", None)]
    assert lag < MAX_LOOP_LAG_S, f"event loop stalled for {lag:.2f}s"


def test_pump_delivers_all_chunks_in_order():
    def stream() -> Iterator[Any]:
        for i in range(200):
            yield _chunk(str(i))

    events = asyncio.run(_collect(_rag(stream)))

    assert [data.text for _, data in events] == [str(i) for i in range(200)]


def test_pump_raises_upstream_error_after_delivered_chunks():
    def stream() -> Iterator[Any]:
        yield _chunk("partial")
        raise TimeoutError("upstream")

    async def scenario() -> list[str]:
        seen: list[str] = []
        with pytest.raises(TimeoutError, match="upstream"):
            async for _, data in chat_routes._pump_gemini_stream(
                cast(Request, _FakeRequest()),
                _rag(stream),
                contents=[],
                system=None,
                fs_names=[],
                metadata_filter=None,
                model="gemini-2.5-flash",
                keepalive_interval=None,
                state=chat_routes._StreamState(last_send=time.monotonic()),
            ):
                seen.append(data.text)
        return seen

    assert asyncio.run(scenario()) == ["partial"]


def test_pump_emits_keepalive_while_waiting():
    def slow() -> Iterator[Any]:
        time.sleep(0.4)
        yield _chunk("hi")

    events = asyncio.run(_collect(_rag(slow), keepalive_interval=0.1))

    kinds = [kind for kind, _ in events]
    assert "keepalive" in kinds
    assert kinds[-1] == "chunk"
