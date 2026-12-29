# SPDX-License-Identifier: Apache-2.0
"""
Reduce the sources a provider cites to what a client may see.

One rule covers every visible field. A name the tenant gave a document may always be
shown. Of a storage location only the file name remains, or the tenant's own name for
the document if the location ends with it. Everything unclear is left out.
"""

from __future__ import annotations

import re
import unicodedata
from typing import Any, Collection, Mapping, Optional
from urllib.parse import unquote

PLACEHOLDER_TITLE = "Source"
_FILE_LOCATION_SCHEMES = {"file", "gs", "s3", "http", "https"}
# At least two characters, so that a Windows drive is no scheme.
_SCHEME_RE = re.compile(r"^([a-z][a-z0-9+.-]+):", re.IGNORECASE)
_DRIVE_RE = re.compile(r"^[a-z]:", re.IGNORECASE)
_PROVIDER_RESOURCE_RE = re.compile(r"(^|/)(fileSearchStores|files|corpora|operations)/[^/.]+(/|$)")
# A location inside other text, such as "See gs://bucket/a.md" or "in /srv/a.md".
_EMBEDDED_LOCATION_RE = re.compile(r"[a-z][a-z0-9+.-]+:/|\s(~?/|[a-z]:/)\S", re.IGNORECASE)
_MAX_DECODING_ROUNDS = 3


def _decode(text: Any) -> Optional[str]:
    """Undo percent-encoding, also if applied repeatedly. None if the result is not trustworthy."""
    if not isinstance(text, str):
        return None
    text = text.strip()
    for _ in range(_MAX_DECODING_ROUNDS):
        if re.search(r"%(23|3f)", text, re.IGNORECASE):
            return None  # an encoded "#" or "?" is either part of a name or hides a query
        decoded = unquote(text)
        if decoded == text:
            break
        text = decoded
    else:
        return None
    if not text or not text.isprintable() or "\ufffd" in text:
        return None
    return unicodedata.normalize("NFC", text.replace("\\", "/"))


def _parse_location(uri: Any) -> Optional[tuple[list[str], bool]]:
    """Path segments of a provider URI, and whether the folders are internal. None if it names no file."""
    path = _decode(uri)
    if path is None:
        return None
    internal = path.startswith(("/", "~")) or bool(_DRIVE_RE.match(path))
    scheme = _SCHEME_RE.match(path)
    if scheme:
        if scheme.group(1).lower() not in _FILE_LOCATION_SCHEMES:
            return None
        internal = True
        path = re.split(r"[?#]", path[scheme.end() :], maxsplit=1)[0]
        if path.startswith("//"):
            path = path[2:].partition("/")[2]  # without host or bucket
    elif path.startswith("//"):
        path = path[2:].partition("/")[2].partition("/")[2]  # without server and share
    if re.search(r"[?#]", path) or _EMBEDDED_LOCATION_RE.search(path) or _PROVIDER_RESOURCE_RE.search(path):
        return None
    segments = [s for s in path.split("/") if s not in ("", ".")]
    if not segments or segments[-1] == ".." or path.endswith("/"):
        return None
    return segments, internal or ".." in segments


def _looks_like_location(title: str) -> bool:
    text = _decode(title)
    if text is None:
        return True
    return bool(
        _EMBEDDED_LOCATION_RE.search(text)
        or re.match(r"^[a-z][a-z0-9+.-]*:\S*/", text, re.IGNORECASE)
        or text.startswith(("/", "~/"))
        or ".." in text.split("/")
        or _PROVIDER_RESOURCE_RE.search(text)
        or re.match(r"^\S*[?#]\S*$", text)
        and re.search(r"[/=]", text)
    )


def candidate_names(citation: Mapping[str, Any]) -> set[str]:
    """Document names a citation may stand for: its fields as they are, and every tail of its paths."""
    names: set[str] = set()
    for value in (citation.get("uri"), citation.get("title")):
        if isinstance(value, str) and value.strip():
            names.add(unicodedata.normalize("NFC", value.strip()))
        location = _parse_location(value)
        if location:
            segments, _internal = location
            names.update("/".join(segments[i:]) for i in range(len(segments)))
    return names


def _public_reference(uri: Any, known_names: Collection[str]) -> dict[str, str]:
    """`uri` and `filename` as a client may see them."""
    if isinstance(uri, str) and (name := unicodedata.normalize("NFC", uri.strip())) in known_names:
        return {"uri": name, "filename": name.rsplit("/", 1)[-1]}
    location = _parse_location(uri)
    if location is None:
        return {}
    segments, internal = location
    if not internal:
        return {"uri": "/".join(segments), "filename": segments[-1]}
    tails = ("/".join(segments[i:]) for i in range(len(segments)))
    known = next((tail for tail in tails if tail in known_names), None)
    return {**({"uri": known} if known else {}), "filename": segments[-1]}


def _public_title(title: Any, reference: Mapping[str, str], known_names: Collection[str]) -> str:
    fallback = reference.get("filename") or PLACEHOLDER_TITLE
    if not isinstance(title, str) or not title.strip():
        return fallback
    if unicodedata.normalize("NFC", title.strip()) in known_names or not _looks_like_location(title):
        return title
    named = _public_reference(title, known_names)
    return named.get("uri") or named.get("filename") or fallback


def public_source(
    citation: Mapping[str, Any], stores: Optional[Mapping[str, int]], known_names: Collection[str]
) -> Optional[dict[str, Any]]:
    """
    The visible fields of one source, or None if it belongs to a store outside this request.

    `stores` maps the queried stores from provider name to ID. `storeId` is only set if the
    provider named the store. If it did not, the field is missing: nothing is inferred.
    """
    if citation.get("source_type") == "web":
        title = _public_title(citation.get("title"), {}, ())
        return {"title": title, "snippet": citation.get("snippet"), "sourceType": "web"}
    store = citation.get("store")
    if store and stores is not None and store not in stores:
        return None
    reference = _public_reference(citation.get("uri"), known_names)
    return {
        "title": _public_title(citation.get("title"), reference, known_names),
        "snippet": citation.get("snippet"),
        **reference,
        **({"storeId": stores[store]} if store and stores else {}),
    }
