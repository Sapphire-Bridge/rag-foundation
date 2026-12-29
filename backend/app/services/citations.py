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
from typing import Any, Callable, Collection, Iterable, Mapping, Optional
from urllib.parse import unquote

PLACEHOLDER_TITLE = "Source"
_FILE_LOCATION_SCHEMES = {"file", "gs", "s3", "http", "https"}
# At least two characters, so that a Windows drive is no scheme.
_SCHEME_RE = re.compile(r"^([a-z][a-z0-9+.-]+):", re.IGNORECASE)
_DRIVE_RE = re.compile(r"^[a-z]:", re.IGNORECASE)
_PROVIDER_RESOURCE_RE = re.compile(r"(^|/)(fileSearchStores|files|corpora|operations)/[^/.]+(/|$)")
# The same as the whole rest of a text: an ID that says nothing about the document's path.
_ONLY_PROVIDER_RESOURCE_RE = re.compile(
    r"(^|/)(fileSearchStores|files|corpora|operations)/[^/.]+(/documents/[^/.]+)?/?$"
)
_STORE_RESOURCE_RE = re.compile(r"(?<![\w.-])(fileSearchStores/[^/?#&;\s]+)")
# A location inside other text, such as "See gs://bucket/a.md", "in /srv/a.md" or "(/srv/a.md)".
_EMBEDDED_LOCATION_RE = re.compile(
    r"[a-z][a-z0-9+.-]+:/"
    r"|[\s(\[{<\"'\u201e\u201c\u201a\u2018\u00ab\u00bb=,;|\u2013\u2014](~?/|[a-z]:/)\S"
    r"|(?<!^[a-z]):~?/\S"  # but not the drive in "C:/a.md"
    r"|(?<!\w)~[a-z_][\w.-]*/\S",
    re.IGNORECASE,
)
# Only for titles, because folders may have such names: "[Note]/srv/a.md", "see ../a.md", "a b.pdf?token=x".
_LOCATION_IN_TITLE_RE = re.compile(
    r"(?<![\w\u20ac$\u00a3%])/[^\s/]+/|(?<![\w.])\.\./|[?#;&][\w.~%-]+=\S|\.[a-z0-9]{1,5}[?#]\S", re.IGNORECASE
)
_FILE_EXTENSION_RE = re.compile(r"\.[a-z][a-z0-9]{0,8}$", re.IGNORECASE)
# A name with one of these is complete. "report.v2" is not. The same list as in scripts/benchmark/metrics.py.
_DOCUMENT_EXTENSION_RE = re.compile(
    r"\.(md|markdown|txt|pdf|docx?|pptx?|xlsx?|csv|tsv|html?|json|xml|rtf|odt|ya?ml|rst)$", re.IGNORECASE
)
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


def _plain_text(value: Any) -> str:
    """Like `_decode`, but for comparisons only: every text has a result, so it must not be shown."""
    text = value if isinstance(value, str) else ""
    for _ in range(_MAX_DECODING_ROUNDS):
        text = unquote(text)
    text = "".join(c if c.isprintable() else " " for c in text)
    return unicodedata.normalize("NFC", text.replace("\\", "/")).strip()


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
    if re.search(r"[?#]|;[\w.~%-]+=", path) or _EMBEDDED_LOCATION_RE.search(path) or _PROVIDER_RESOURCE_RE.search(path):
        return None
    segments = [s for s in path.split("/") if s not in ("", ".")]
    if not segments or segments[-1] == ".." or path.endswith("/"):
        return None
    return segments, internal or ".." in segments


def named_stores(value: Any) -> set[str]:
    """
    Provider names of the stores in a resource name or URL, for example "fileSearchStores/a".

    Nothing here is shown to anyone, so unlike in `_decode` no encoding makes the text unusable.
    """
    return set(_STORE_RESOURCE_RE.findall(_plain_text(value)))


def _is_shortened(value: Any, sent: Optional[str]) -> bool:
    """Whether `sent`, the visible form of a provider field, lacks something that tells documents apart."""
    if not isinstance(value, str) or not value.strip():
        return False
    if sent and unicodedata.normalize("NFC", sent.strip()) == unicodedata.normalize("NFC", value.strip()):
        return False
    if location := _parse_location(value):
        segments, _internal = location
        return len(segments) > 1 and not (sent and _is_same_name("/".join(segments), sent))
    text = _decode(value)
    if text is None:
        return True
    if _ONLY_PROVIDER_RESOURCE_RE.search(text):
        return False
    rest = _SCHEME_RE.sub("", text)
    if rest.startswith("//"):
        rest = rest[2:].partition("/")[2]
    return bool(rest.strip("/"))


def _looks_like_location(title: str) -> bool:
    text = _decode(title)
    if text is None:
        return True
    return bool(
        _EMBEDDED_LOCATION_RE.search(text)
        or _LOCATION_IN_TITLE_RE.search(text)
        or re.match(r"^[a-z][a-z0-9+.-]*:\S*/", text, re.IGNORECASE)
        or text.startswith(("/", "~/"))
        or ".." in text.split("/")
        or _PROVIDER_RESOURCE_RE.search(text)
        or re.match(r"^\S*[?#]\S*$", text)
        and re.search(r"[/=]", text)
    )


def _document_key(name: str) -> str:
    return unicodedata.normalize("NFC", name.strip()).replace("\\", "/").lower()


def _is_same_name(reference: str, name: str) -> bool:
    """Whether a reference means this name, apart from upper case and an extension it leaves out."""
    ref, key = _document_key(reference), _document_key(name)
    stem, dot, _extension = key.rpartition(".")
    return ref == key or bool(dot) and ref == stem and not _DOCUMENT_EXTENSION_RE.search(ref)


def _is_end_of(reference: str, name: str) -> bool:
    """Whether a document name ends with a reference, by whole folders."""
    ref, key = _document_key(reference), _document_key(name)
    return _is_same_name(ref, "/".join(key.split("/")[-len(ref.split("/")) :]))


def _filename(path: str) -> str:
    return path.rsplit("/", 1)[-1]


def _possible_names(title: str) -> list[str]:
    """
    Document names that a title as a whole may stand for, although it looks like a location.

    "Policies (2026)/HR/salary.md" looks like text followed by "/HR/salary.md", and "C#/salary"
    like a fragment. Only the names in the store tell what they are.
    """
    whole = _plain_text(title)
    without_query = re.sub(r"(\.[a-z0-9]{1,8})[?#;].*$|[?#;&][\w.~%-]+=.*$", r"\1", whole, flags=re.IGNORECASE)
    return list(dict.fromkeys(name for name in (title.strip(), whole, without_query.strip()) if name))


def _possible_files(title: str) -> set[str]:
    """File names that a title or a location in it ends with."""
    ends = [*_possible_names(title), re.split(r"[?#]", _plain_text(title), maxsplit=1)[0].strip()]
    return {name for end in ends if (name := _filename(end).strip().rstrip(")]}>\"'\u201c\u201d\u2019\u00bb"))}


def _needs_all_names(text: str) -> bool:
    """Whether only the document names in the store can tell if this text means one of them."""
    if not _looks_like_location(text) or _ONLY_PROVIDER_RESOURCE_RE.search(_plain_text(text)):
        return False
    location = _parse_location(text)
    return not (location and location[1]) and not re.match(r"[a-z][a-z0-9+.-]+:/", text.strip(), re.IGNORECASE)


def similar_names(read_names: Callable[[], Iterable[str]], candidates: Collection[str]) -> set[str]:
    """
    Which document names end with the file name of a title that only the store can explain.

    `read_names` returns all names. It is called only if there is such a title, which is rare.
    """
    files = {file for candidate in candidates if _needs_all_names(candidate) for file in _possible_files(candidate)}
    if not files:
        return set()
    return {name for name in read_names() if any(_is_same_name(file, _filename(name)) for file in files)}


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


def _contradicts(title: str, filename: Optional[str], known_names: Optional[Collection[str]]) -> bool:
    """
    Whether a title that is not shown may name another document than `filename`, which replaces it.

    A description or an ID does not. Another folder of the same file is left to `shortened`.
    """
    text, files = _plain_text(title), _possible_files(title)
    if _ONLY_PROVIDER_RESOURCE_RE.search(text) or (filename and any(_is_same_name(f, filename) for f in files)):
        return False
    if known_names is None or any(_is_same_name(file, _filename(name)) for file in files for name in known_names):
        return True
    in_other_text = _EMBEDDED_LOCATION_RE.search(_SCHEME_RE.sub("", text))
    return not in_other_text and any(_FILE_EXTENSION_RE.search(file) for file in files)


def _public_title(title: Any, reference: Mapping[str, str], known_names: Optional[Collection[str]]) -> tuple[str, bool]:
    """The visible title, and whether it replaces one that may name another document."""
    fallback = reference.get("filename") or PLACEHOLDER_TITLE
    if not isinstance(title, str) or not title.strip():
        return fallback, False
    names = known_names or ()
    if unicodedata.normalize("NFC", title.strip()) in names or not _looks_like_location(title):
        return title, False
    location = _parse_location(title)
    if location and location[1]:  # a storage location with a file name of its own
        named = _public_reference(title, names)
        return named.get("uri") or named["filename"], False
    meant: list[str] = []
    for possible in _possible_names(title):
        same = [possible] if possible in names else [name for name in names if _is_same_name(possible, name)]
        if len(same) == 1:
            return same[0], False
        meant += same
    uri = reference.get("uri") or reference.get("filename")
    if uri and meant and not any(_is_end_of(uri, name) for name in meant):
        return fallback, True  # the title fits several documents, but not the one of the URI
    return fallback, _contradicts(title, reference.get("filename"), known_names)


def public_source(
    citation: Mapping[str, Any], stores: Optional[Mapping[str, int]], known_names: Optional[Collection[str]]
) -> Optional[dict[str, Any]]:
    """
    The visible fields of one source, or None if it belongs to a store outside this request.

    `stores` maps the queried stores from provider name to ID. `storeId` is only set if the
    provider named the store. If it did not, the field is missing: nothing is inferred.
    `known_names` are the documents in these stores that the citation may mean, or None if
    they could not be looked up.
    `shortened` lists the fields of which a part had to be left out, so that nobody takes
    the rest for all the provider said. `titleReplaced` is set if the title is not the
    provider's, which may have named another document: it says nothing beyond the URI.
    """
    if citation.get("source_type") == "web":
        title, _replaced = _public_title(citation.get("title"), {}, ())
        return {"title": title, "snippet": citation.get("snippet"), "sourceType": "web"}
    store = citation.get("store")
    if store and stores is not None and store not in stores:
        return None
    reference = _public_reference(citation.get("uri"), known_names or ())
    title, replaced = _public_title(citation.get("title"), reference, known_names)
    sent = {"uri": reference.get("uri") or reference.get("filename"), "title": title}
    shortened = [key for key, value in sent.items() if _is_shortened(citation.get(key), value)]
    return {
        "title": title,
        "snippet": citation.get("snippet"),
        **reference,
        **({"storeId": stores[store]} if store and stores else {}),
        **({"shortened": shortened} if shortened else {}),
        **({"titleReplaced": True} if replaced else {}),
    }
