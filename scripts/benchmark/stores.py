# SPDX-License-Identifier: Apache-2.0
"""Prepare the stores of a benchmark run and prove what they contain."""

from __future__ import annotations

import hashlib
import unicodedata
from dataclasses import dataclass, field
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
class _LocalFile:
    path: Path
    sha256: str


@dataclass(frozen=True)
class PreparedStore:
    id: int
    name: str
    inventory: list[StoredDocument]
    docs_path: str
    content_verified: bool
    documents: list[tuple[Any, ...]] = field(default_factory=list)  # the checked state of the store
    files: Mapping[str, _LocalFile] = field(default_factory=dict)  # the checked state of docs_path


def _local_files(docs_path: Path) -> dict[str, _LocalFile]:
    """
    Files to index by relative path, which is also their display name in the store.

    Hidden files and everything in hidden folders are never documents (.DS_Store, .git).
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
        try:
            files[name] = _LocalFile(path, hashlib.sha256(path.read_bytes()).hexdigest())
        except OSError as exc:
            raise InvalidRun([run_error("docs_path_unreadable", f"Cannot read {path}: {exc}", document=name)]) from exc
    if not files:
        raise InvalidRun([run_error("docs_path_empty", f"No documents found under {docs_path}")])
    return files


def _check_documents(
    files: Mapping[str, _LocalFile], documents: list[dict[str, Any]]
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
        stored_sha256 = found[0].get("content_sha256")
        if not stored_sha256:
            message = f"{name} is in the store, but the backend has no checksum of its content"
            errors.append(run_error("unverified_document", message, document=name))
        elif stored_sha256 != file.sha256:
            errors.append(run_error("changed_document", f"{name} has other content in the store", document=name))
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
    """
    Documents that are or may be in the index.

    A failed upload is left out only if the backend says that its outcome is certain. After a
    timeout, for example, the provider may still have indexed it.
    """
    return [
        d
        for d in client.list_documents(store_id)
        if d.get("status") != "ERROR" or d.get("indexing_unsettled") is not False
    ]


def _unsettled(documents: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Errors for failed uploads that may be in the index. Deleting them here would only hide them."""
    names = [d.get("display_name") or d.get("filename") for d in documents if d.get("status") == "ERROR"]
    message = "failed, but the provider may still have indexed it. Use a new store"
    return [run_error("unsettled_document", f"The upload of {n} {message}", document=n) for n in names]


def _state(documents: list[dict[str, Any]]) -> list[tuple[Any, ...]]:
    keys = ("id", "display_name", "content_sha256", "size_bytes", "status")
    return sorted((tuple(d.get(key) for key in keys) for d in documents), key=lambda row: int(row[0]))


def _upload(client: Any, store_id: int, name: str, file: _LocalFile, max_upload_mb: int) -> Optional[dict[str, Any]]:
    try:
        done = client.upload_and_poll(store_id, file.path, max_upload_mb, display_name=name)
        reason = "indexing failed"
    except Exception as exc:
        done, reason = False, f"{type(exc).__name__}: {exc}"
    print(f"[upload] {name}: {'DONE' if done else f'ERROR ({reason})'}")
    return None if done else run_error("upload_failed", f"{name}: {reason}", document=name)


def prepare_store(
    client: Any,
    store_id: int,
    name: str,
    docs_path: Optional[Path],
    *,
    upload: bool,
    max_upload_mb: int,
) -> PreparedStore:
    """
    Make sure the store holds exactly the files under `docs_path`, all indexed.

    Missing files are uploaded. Everything else that does not fit raises InvalidRun;
    nothing is deleted. The proof is the checksum the backend took of the bytes it
    received, so it holds whatever happens to a file while it is sent. Without
    `docs_path`, only the live document list is known and the content counts as not verified.
    """
    documents = _indexed_documents(client, store_id)
    files: dict[str, _LocalFile] = {}
    if errors := _unsettled(documents):
        pass
    elif docs_path is None:
        errors = [
            run_error("document_not_ready", f"{d.get('filename')} is not indexed (status {d.get('status')})")
            for d in documents
            if d.get("status") != "DONE"
        ]
        if not documents:
            errors = [run_error("store_empty", f"Store {name} holds no indexed document")]
    else:
        files = _local_files(docs_path)
        missing, errors = _check_documents(files, documents)
        if missing and not errors and upload:
            failures = [_upload(client, store_id, n, files[n], max_upload_mb) for n in missing]
            errors = [f for f in failures if f]
            if not errors:
                documents = _indexed_documents(client, store_id)
                missing, errors = _check_documents(files, documents)
        if not any(e["code"] == "upload_failed" for e in errors):
            errors += [run_error("missing_document", f"{n} is not in the store", document=n) for n in missing]
    if errors:
        raise InvalidRun([{**e, "store": name} for e in errors])
    # The list that has just been checked, not a new one.
    inventory = [
        StoredDocument(int(d["id"]), tuple(n for n in (d.get("display_name"), d.get("filename")) if n))
        if docs_path is None
        else StoredDocument(int(d["id"]), (str(d["display_name"]),))
        for d in documents
    ]
    path = "" if docs_path is None else docs_path.as_posix()
    return PreparedStore(store_id, name, inventory, path, docs_path is not None, _state(documents), files)


def check_files_unchanged(store: PreparedStore) -> None:
    """
    Raise InvalidRun if the files under docs_path are no longer those the store was compared with.

    Files are read one after the other, so the first reading can mix two versions of the
    folder. If a second one gives the same result, all files existed together in between.
    """
    if store.content_verified and _local_files(Path(store.docs_path)) != store.files:
        message = f"The files under {store.docs_path} changed while store {store.name} was prepared"
        raise InvalidRun([run_error("docs_path_changed", message, store=store.name)])


def check_unchanged(client: Any, store: PreparedStore) -> list[dict[str, Any]]:
    """Errors if the store no longer holds what was checked before the questions."""
    documents = _indexed_documents(client, store.id)
    errors = [{**error, "store": store.name} for error in _unsettled(documents)]
    # Before the questions there was no failed upload in the list, or the run would not have started.
    if _state([d for d in documents if d.get("status") != "ERROR"]) != store.documents:
        message = f"The documents in store {store.name} changed while the questions were running"
        errors.append(run_error("store_changed", message, store=store.name))
    return errors
