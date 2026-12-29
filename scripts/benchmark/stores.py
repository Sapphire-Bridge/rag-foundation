# SPDX-License-Identifier: Apache-2.0
"""Prepare the stores of a benchmark run and prove what they contain."""

from __future__ import annotations

import hashlib
import json
import os
import re
import unicodedata
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping, Optional

from .metrics import StoredDocument


class InvalidRun(Exception):
    """The run cannot measure quality. `errors` goes to summary.json."""

    def __init__(self, errors: list[dict[str, Any]]) -> None:
        super().__init__("; ".join(str(e["message"]) for e in errors))
        self.errors = errors


def run_error(code: str, message: str, **details: Any) -> dict[str, Any]:
    return {"code": code, "message": message, **details}


@dataclass(frozen=True)
class PreparedStore:
    id: int
    name: str
    inventory: list[StoredDocument]
    docs_path: str
    content_verified: bool


@dataclass(frozen=True)
class _LocalFile:
    path: Path
    size: int
    sha256: str


def _local_files(docs_path: Path) -> dict[str, _LocalFile]:
    """
    Files to index by relative path, which is also their display name in the store.

    Hidden files and everything in hidden folders are never documents (.DS_Store, .git,
    our own .uploads.<store>.done).
    """
    if not docs_path.is_dir():
        raise InvalidRun([run_error("docs_path_missing", f"docs_path {docs_path} is not a directory")])
    files: dict[str, _LocalFile] = {}
    for path in sorted(docs_path.rglob("*")):
        relative = path.relative_to(docs_path)
        if any(part.startswith(".") for part in relative.parts) or not path.is_file():
            continue
        name = unicodedata.normalize("NFC", relative.as_posix())
        if name in files:
            raise InvalidRun([run_error("duplicate_name", f"Two files are both named {name}", document=name)])
        content = path.read_bytes()
        files[name] = _LocalFile(path, len(content), hashlib.sha256(content).hexdigest())
    if not files:
        raise InvalidRun([run_error("docs_path_empty", f"No documents found under {docs_path}")])
    return files


class _Manifest:
    """
    Which file content the runner uploaded as which document, per store.

    It lies in `<docs_path>/.uploads.<store>.done` and is only a hint: the key is the
    unique provider name of the store, and every entry must match the live document list.
    """

    def __init__(self, docs_path: Path, store_name: str, fs_name: str) -> None:
        safe_name = re.sub(r"[^\w.-]", "_", store_name)
        self._path = docs_path / f".uploads.{safe_name}.done"
        self._fs_name = fs_name
        self._stores: dict[str, dict[str, Any]] = {}
        try:
            content = json.loads(self._path.read_text(encoding="utf-8"))
            self._stores = {k: v for k, v in content["stores"].items() if isinstance(v, dict)}
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            pass  # missing, or the plain "ok" of older versions: proves nothing

    def sha256_of(self, name: str, document: Mapping[str, Any]) -> Optional[str]:
        entry = self._stores.get(self._fs_name, {}).get(name)
        if not isinstance(entry, dict):
            return None
        if any(entry.get(key) != document.get(key) for key in ("id", "created_at", "size_bytes")):
            return None
        return entry.get("sha256")

    def record(self, name: str, document: Mapping[str, Any], sha256: str) -> None:
        entry = {key: document.get(key) for key in ("id", "created_at", "size_bytes")}
        self._stores.setdefault(self._fs_name, {})[name] = {**entry, "sha256": sha256}
        temporary = self._path.with_name(self._path.name + ".tmp")
        temporary.write_text(json.dumps({"stores": self._stores}, indent=2, ensure_ascii=False), encoding="utf-8")
        os.replace(temporary, self._path)


def _check_documents(
    files: Mapping[str, _LocalFile], documents: list[dict[str, Any]], manifest: _Manifest
) -> tuple[list[str], list[dict[str, Any]]]:
    """Compare the files with the documents in the store. Returns missing names and errors."""
    missing, errors = [], []
    for name, file in files.items():
        found = [d for d in documents if d.get("display_name") == name]
        if not found:
            missing.append(name)
            continue
        if len(found) > 1:
            errors.append(run_error("duplicate_document", f"{name} is in the store {len(found)} times", document=name))
            continue
        uploaded_sha256 = manifest.sha256_of(name, found[0])
        if uploaded_sha256 is None:
            message = f"{name} is in the store, but nothing proves which content was uploaded"
            errors.append(run_error("unverified_document", message, document=name))
        elif uploaded_sha256 != file.sha256 or found[0].get("size_bytes") != file.size:
            errors.append(run_error("changed_document", f"{name} has changed since its upload", document=name))
        elif found[0].get("status") != "DONE":
            message = f"{name} is not indexed (status {found[0].get('status')})"
            errors.append(run_error("document_not_ready", message, document=name))
    for document in documents:
        if document.get("display_name") not in files:
            title = document.get("display_name") or document.get("filename")
            message = f"{title} is in the store, but not under docs_path"
            errors.append(run_error("unexpected_document", message, document=title))
    return missing, errors


def _indexed_documents(client: Any, store_id: int) -> list[dict[str, Any]]:
    """Live documents of the store. A failed upload is not in the index, so ERROR rows do not count."""
    return [d for d in client.list_documents(store_id) if d.get("status") != "ERROR"]


def _upload(
    client: Any, store_id: int, name: str, file: _LocalFile, manifest: _Manifest, max_upload_mb: int
) -> Optional[dict[str, Any]]:
    def remember(document_id: int) -> None:
        # Before indexing ends, so that an interrupted run can be continued.
        for document in client.list_documents(store_id):
            if document.get("id") == document_id:
                manifest.record(name, document, file.sha256)

    try:
        done = client.upload_and_poll(store_id, file.path, max_upload_mb, display_name=name, on_accepted=remember)
        reason = "indexing failed"
    except Exception as exc:
        done, reason = False, f"{type(exc).__name__}: {exc}"
    print(f"[upload] {name}: {'DONE' if done else f'ERROR ({reason})'}")
    return None if done else run_error("upload_failed", f"{name}: {reason}", document=name)


def prepare_store(
    client: Any,
    store: Mapping[str, Any],
    name: str,
    docs_path: Optional[Path],
    *,
    upload: bool,
    max_upload_mb: int,
) -> PreparedStore:
    """
    Make sure the store holds exactly the files under `docs_path`, all indexed.

    Missing files are uploaded. Everything else that does not fit raises InvalidRun;
    nothing is deleted. Without `docs_path`, only the live document list is known and
    the content counts as not verified.
    """
    store_id = int(store["id"])
    if docs_path is None:
        documents = _indexed_documents(client, store_id)
        errors = [
            run_error("document_not_ready", f"{d.get('filename')} is not indexed (status {d.get('status')})")
            for d in documents
            if d.get("status") != "DONE"
        ]
        if not documents:
            errors = [run_error("store_empty", f"Store {name} holds no indexed document")]
        if errors:
            raise InvalidRun([{**e, "store": name} for e in errors])
        inventory = [
            StoredDocument(int(d["id"]), tuple(n for n in (d.get("display_name"), d.get("filename")) if n))
            for d in documents
        ]
        return PreparedStore(store_id, name, inventory, "", content_verified=False)

    files = _local_files(docs_path)
    manifest = _Manifest(docs_path, name, str(store["fs_name"]))
    missing, errors = _check_documents(files, _indexed_documents(client, store_id), manifest)
    if missing and not errors and upload:
        failures = [_upload(client, store_id, n, files[n], manifest, max_upload_mb) for n in missing]
        errors = [f for f in failures if f]
        if not errors:
            missing, errors = _check_documents(files, _indexed_documents(client, store_id), manifest)
    if not any(e["code"] == "upload_failed" for e in errors):
        errors += [run_error("missing_document", f"{n} is not in the store", document=n) for n in missing]
    if errors:
        raise InvalidRun([{**e, "store": name} for e in errors])
    documents = _indexed_documents(client, store_id)
    inventory = [StoredDocument(int(d["id"]), (str(d["display_name"]),)) for d in documents]
    return PreparedStore(store_id, name, inventory, docs_path.as_posix(), content_verified=True)
