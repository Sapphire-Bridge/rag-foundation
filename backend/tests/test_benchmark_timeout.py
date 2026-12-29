# SPDX-License-Identifier: Apache-2.0
"""`--timeout` as the upper limit of a whole attempt, against a real local HTTP server."""

from __future__ import annotations

import socket
import threading
import time
from typing import Any, Callable, Iterator

import httpx
import pytest

from tests.fixtures.benchmark import DONE, FINISH, delta, load

runner = load("run_benchmark")
TIMEOUT_S = 1.0
LATE_S = 0.8  # shortly before the limit
LIMIT_S = 1.5  # room for a busy machine, but less than a second full timeout
GIVE_UP_S = 4.0  # the server ends a stalled response itself, so that a faulty client returns too
HEAD = b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nConnection: close\r\n\r\n"
BUSY = b"HTTP/1.1 429 Too Many Requests\r\nRetry-After: 2\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"

Script = Callable[[socket.socket, threading.Event], None]
_real_send = httpx.HTTPTransport.handle_request
_real_async_send = httpx.AsyncHTTPTransport.handle_async_request


def _assert_loopback(request: httpx.Request) -> None:
    if request.url.host not in ("127.0.0.1", "localhost"):
        raise RuntimeError(f"HTTP call to {request.url.host} blocked in tests!")


@pytest.fixture
def loopback_http(_block_http_clients: None, monkeypatch: pytest.MonkeyPatch) -> None:
    """The suite blocks HTTP clients. Allow this machine here and keep everything else blocked."""

    def send(transport: httpx.HTTPTransport, request: httpx.Request) -> httpx.Response:
        _assert_loopback(request)
        return _real_send(transport, request)

    async def async_send(transport: httpx.AsyncHTTPTransport, request: httpx.Request) -> httpx.Response:
        _assert_loopback(request)
        return await _real_async_send(transport, request)

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", send)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", async_send)


@pytest.fixture
def serve(loopback_http: None) -> Iterator[Callable[..., Any]]:
    """Start a server that answers the n-th connection with the n-th script; returns the client."""
    stop = threading.Event()
    listener = socket.create_server(("127.0.0.1", 0))
    threads: list[threading.Thread] = []

    def start(*scripts: Script) -> Any:
        def run() -> None:
            for script in scripts:
                try:
                    connection, _address = listener.accept()
                except OSError:
                    return
                with connection:
                    connection.recv(65536)
                    try:
                        script(connection, stop)
                    except OSError:
                        pass  # the client has hung up

        threads.append(threading.Thread(target=run, daemon=True))
        threads[0].start()
        port = listener.getsockname()[1]
        return runner.ApiClient(f"http://127.0.0.1:{port}/api", token="test", timeout=TIMEOUT_S)

    yield start
    stop.set()
    listener.close()
    for thread in threads:
        thread.join(5)


def _drip(connection: socket.socket, stop: threading.Event, data: bytes) -> None:
    end = time.monotonic() + GIVE_UP_S
    while time.monotonic() < end and not stop.wait(0.05):
        connection.sendall(data)


def _silent(connection: socket.socket, stop: threading.Event) -> None:
    stop.wait(GIVE_UP_S)


def _late_line_then_silence(connection: socket.socket, stop: threading.Event) -> None:
    connection.sendall(HEAD + delta("14").encode())
    stop.wait(LATE_S)
    connection.sendall(b": keepalive\n\n")
    stop.wait(GIVE_UP_S)


def _bytes_without_line_break(connection: socket.socket, stop: threading.Event) -> None:
    connection.sendall(HEAD + delta("14").encode())
    _drip(connection, stop, b"x")


def _steady_keepalives(connection: socket.socket, stop: threading.Event) -> None:
    connection.sendall(HEAD + delta("14").encode())
    _drip(connection, stop, b": keepalive\n\n")


def _slow_headers(connection: socket.socket, stop: threading.Event) -> None:
    connection.sendall(b"HTTP/1.1 200 OK\r\nX-Slow: ")
    _drip(connection, stop, b"x")


def _late_headers_then_silence(connection: socket.socket, stop: threading.Event) -> None:
    stop.wait(LATE_S)
    connection.sendall(HEAD + delta("14").encode())
    stop.wait(GIVE_UP_S)


def _complete(connection: socket.socket, stop: threading.Event) -> None:
    connection.sendall(HEAD + delta("14").encode())
    stop.wait(TIMEOUT_S / 4)
    connection.sendall((FINISH + DONE).encode())


def _logged_in(connection: socket.socket, stop: threading.Event) -> None:
    body = b'{"access_token": "abc"}'
    connection.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: %d\r\nConnection: close\r\n\r\n%s" % (len(body), body))


def _busy(connection: socket.socket, stop: threading.Event) -> None:
    connection.sendall(BUSY)


@pytest.mark.parametrize(
    ("script", "text"),
    [
        (_silent, ""),
        (_slow_headers, ""),
        (_late_headers_then_silence, "14"),
        (_late_line_then_silence, "14"),
        (_bytes_without_line_break, "14"),
        (_steady_keepalives, "14"),
    ],
)
def test_timeout_limits_the_whole_attempt(serve, script, text):
    client = serve(script)

    started = time.monotonic()
    result = client.ask(1, "q")
    elapsed = time.monotonic() - started

    assert elapsed < LIMIT_S, f"attempt took {elapsed:.1f} s with a timeout of {TIMEOUT_S} s"
    assert elapsed >= TIMEOUT_S * 0.9
    assert (result.status, result.text, result.attempts) == ("timeout", text, 1)


def test_timeout_includes_a_hanging_name_resolution(loopback_http, monkeypatch):
    release = threading.Event()

    def hang(*args: Any, **kwargs: Any) -> Any:
        release.wait(GIVE_UP_S)
        raise socket.gaierror("no answer")

    monkeypatch.setattr(socket, "getaddrinfo", hang)
    client = runner.ApiClient("http://localhost:9/api", token="test", timeout=TIMEOUT_S)

    started = time.monotonic()
    result = client.ask(1, "q")
    elapsed = time.monotonic() - started
    release.set()

    assert elapsed < LIMIT_S, f"attempt took {elapsed:.1f} s with a timeout of {TIMEOUT_S} s"
    assert (result.status, result.attempts) == ("timeout", 1)


def test_chat_attempt_and_login_get_exactly_the_configured_limit(serve, monkeypatch):
    """The other tests need room for a busy machine and would not notice a slightly longer limit."""
    limits: list[float | None] = []
    real_timeout = runner.asyncio.timeout

    def record(delay: float | None) -> Any:
        limits.append(delay)
        return real_timeout(delay)

    client = serve(_complete, _logged_in)
    monkeypatch.setattr(runner.asyncio, "timeout", record)

    assert client.ask(1, "q").status == "ok"
    logged_in = runner.ApiClient.from_credentials(client.base_url, "you@example.com", None, timeout=0.9)

    assert limits == [TIMEOUT_S, 0.9]
    assert logged_in.session.headers["Authorization"] == "Bearer abc"
    assert logged_in.timeout == 0.9


@pytest.mark.parametrize("password", [None, "test"])
@pytest.mark.parametrize("script", [_silent, _slow_headers, _bytes_without_line_break])
def test_timeout_limits_the_login(serve, script, password):
    client = serve(script)

    started = time.monotonic()
    with pytest.raises(httpx.TimeoutException):
        runner.ApiClient.from_credentials(client.base_url, "you@example.com", password, timeout=TIMEOUT_S)
    elapsed = time.monotonic() - started

    assert TIMEOUT_S * 0.9 <= elapsed < LIMIT_S, f"login took {elapsed:.1f} s with a timeout of {TIMEOUT_S} s"


def test_only_loopback_is_reachable(loopback_http):
    with pytest.raises(RuntimeError, match="blocked in tests"):
        httpx.Client().get("http://example.com/")


def test_complete_answer_within_the_timeout_is_ok(serve):
    result = serve(_complete).ask(1, "q")

    assert (result.status, result.text) == ("ok", "14")


def test_waits_between_attempts_do_not_count_towards_the_timeout(serve):
    result = serve(_busy, _complete).ask(1, "q")

    assert (result.status, result.text, result.attempts) == ("ok", "14", 2)
    assert result.wait_ms == 2000 > TIMEOUT_S * 1000
    assert result.latency_ms < TIMEOUT_S * 1000
