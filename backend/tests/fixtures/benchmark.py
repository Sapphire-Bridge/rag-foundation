# SPDX-License-Identifier: Apache-2.0
"""Load scripts/benchmark and run it against an in-memory backend."""

from __future__ import annotations

import email
import email.policy
import importlib
import importlib.util
import json
import sys
import threading
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable

import httpx

from app.routes import chat as chat_routes
from app.services.gemini_rag import GeminiRag

BENCHMARK_DIR = Path(__file__).resolve().parents[3] / "scripts" / "benchmark"
DONE = "data: [DONE]\n\n"
FINISH = chat_routes._finish_frame(prompt_tokens=1, completion_tokens=1, model="gemini-2.5-flash")


def load(module: str) -> Any:
    """Load under an alias: `scripts` already resolves to backend/scripts in this suite."""
    alias = "rag_benchmark"
    if alias not in sys.modules:
        spec = importlib.util.spec_from_file_location(
            alias, BENCHMARK_DIR / "__init__.py", submodule_search_locations=[str(BENCHMARK_DIR)]
        )
        assert spec and spec.loader
        package = importlib.util.module_from_spec(spec)
        sys.modules[alias] = package
        spec.loader.exec_module(package)
    return importlib.import_module(f"{alias}.{module}")


def delta(text: Any) -> str:
    return f"data: {json.dumps({'type': 'text-delta', 'id': 't', 'delta': text})}\n\n"


def source_frames(*sources: dict[str, Any], stores: dict[str, int]) -> str:
    """Send provider sources through the backend's own extraction and SSE formatting."""
    chunks = [
        SimpleNamespace(
            retrieved_context=SimpleNamespace(
                title=s.get("title"), uri=s.get("uri"), text="excerpt", file_search_store=s.get("store")
            )
        )
        for s in sources
    ]
    response = SimpleNamespace(
        candidates=[SimpleNamespace(grounding_metadata=SimpleNamespace(grounding_chunks=chunks))]
    )
    return "".join(chat_routes._citation_frames(GeminiRag, response, stores))


def answer(text: str, *sources: dict[str, Any], stores: dict[str, int] | None = None) -> str:
    return delta(text) + source_frames(*sources, stores=stores or {}) + FINISH + DONE


def parse_upload(request: httpx.Request) -> tuple[dict[str, str], str, bytes]:
    """Form fields, file name and decoded file content of a multipart upload."""
    head = f"Content-Type: {request.headers['content-type']}\r\n\r\n".encode()
    message = email.message_from_bytes(head + request.read(), policy=email.policy.HTTP)
    fields: dict[str, str] = {}
    filename, content = "", b""
    for part in message.iter_parts():
        payload = part.get_payload(decode=True)
        assert isinstance(payload, bytes)
        if part.get_filename():
            filename, content = str(part.get_filename()), payload
        else:
            fields[str(part.get_param("name", header="content-disposition"))] = payload.decode()
    return fields, filename, content


@dataclass
class FakeBackend:
    """One database of one user. `reply(question, store_id)` returns an SSE body or a response."""

    reply: Callable[[str, int], str | httpx.Response] = lambda _question, _store_id: answer("-")
    key: str = "a"  # makes provider store names differ between databases
    stores: list[dict[str, Any]] = field(default_factory=list)
    documents: list[dict[str, Any]] = field(default_factory=list)
    uploads: list[str] = field(default_factory=list)
    chats: list[dict[str, Any]] = field(default_factory=list)
    index_status: Callable[[str], str] = lambda _name: "DONE"
    on_upload: Callable[[str], None] = lambda _name: None
    lock: Any = field(default_factory=threading.Lock)

    def store_map(self) -> dict[str, int]:
        return {s["fs_name"]: s["id"] for s in self.stores}

    def add_document(self, store_id: int, name: str, status: str = "DONE", size: int = 1) -> dict[str, Any]:
        number = len(self.documents) + 1
        document = {
            "id": number,
            "store_id": store_id,
            "filename": name.rsplit("/", 1)[-1],
            "display_name": name,
            "status": status,
            "size_bytes": size,
            "created_at": f"2026-01-01T00:00:{number:02}+{self.key}",
        }
        self.documents.append(document)
        return document

    def handle(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path.removeprefix("/api")
        if path == "/stores":
            if request.method == "POST":
                number = len(self.stores) + 1
                name = json.loads(request.read())["display_name"]
                row = {"id": number, "display_name": name, "fs_name": f"fileSearchStores/{self.key}-{number}"}
                self.stores.insert(0, row)
                return httpx.Response(200, json=row)
            return httpx.Response(200, json=self.stores)
        if path == "/upload":
            fields, filename, content = parse_upload(request)
            name = fields.get("displayName") or filename
            self.on_upload(name)
            with self.lock:
                self.uploads.append(name)
                document = self.add_document(int(fields["storeId"]), name, self.index_status(name), len(content))
            return httpx.Response(200, json={"op_id": f"doc-{document['id']}", "document_id": document["id"]})
        if path.startswith("/upload/op-status/"):
            number = int(path.rsplit("-", 1)[1])
            return httpx.Response(200, json={"status": self.documents[number - 1]["status"]})
        if path.startswith("/documents/store/"):
            store_id = int(path.rsplit("/", 1)[1])
            return httpx.Response(200, json=[d for d in self.documents if d["store_id"] == store_id])
        assert path == "/chat", path
        body = json.loads(request.read())
        with self.lock:
            self.chats.append(body)
        reply = self.reply(body["question"], body["storeIds"][0])
        return httpx.Response(200, text=reply) if isinstance(reply, str) else reply

    def client(self) -> Any:
        return api_client(self.handle)


def api_client(handler: Callable[[httpx.Request], httpx.Response]) -> Any:
    client = load("run_benchmark").ApiClient("http://test/api", token="test")
    client.session = httpx.Client(transport=httpx.MockTransport(handler))
    client.chat_transport = httpx.MockTransport(handler)
    return client


@dataclass
class Bench:
    """A benchmark in a temporary folder."""

    root: Path
    questions: list[dict[str, Any]]
    files: dict[str, str]
    options: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        self.docs = self.root / "docs"
        self.out = self.root / "out"
        self.docs.mkdir(exist_ok=True)
        for name, content in self.files.items():
            path = self.docs / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content)

    def run(self, backend: FakeBackend, **kwargs: Any) -> dict[str, Any]:
        """Run and return the content of summary.json."""
        runner = load("run_benchmark")
        path = self.root / "questions.jsonl"
        path.write_text("".join(json.dumps(q) + "\n" for q in self.questions))
        config = {"display_name": "bench", "questions": str(path), "docs_path": str(self.docs), **self.options}
        runner.run_benchmark(backend.client(), runner.BenchmarkDef.from_dict("test", config), self.out, **kwargs)
        return json.loads((self.out / "summary.json").read_text())

    def rows(self) -> list[dict[str, Any]]:
        path = self.out / "results.jsonl"
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []
