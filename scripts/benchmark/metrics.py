import math
import re
import statistics
import unicodedata
from typing import Any, Iterable, Mapping, NamedTuple, Optional, Sequence

ARTICLES = {"a", "an", "the"}
# Heuristics for English answers. A refusal says that the answer is missing.
_STATED = (
    r"(specified|stated|mentioned|included|provided|available|given|disclosed|covered|known|listed|named|documented"
    r"|described|identified)"
)
_REFUSAL_RE = re.compile(
    r"\bi (do not|don't) (know|have)\b"
    r"|\b(can not|cannot|can't|could not|couldn't|unable to|not able to) "
    r"(find|answer|determine|provide|locate|tell|say|be (found|determined|answered))\b"
    r"|\bno (specific |relevant |further )?(answer|information|details|mention|data|indication)\b"
    r"|\bnot sure\b"
    rf"|\b(is|are|was|were) not {_STATED}\b"
    rf"|\b(isn't|aren't|wasn't|weren't) {_STATED}\b"
    r"|\b(is|are|was|were|remains?|stays?) (silent|unspecified|unstated|unknown)\b"
    r"|\b(documents?|context|texts?|sources?|files?|materials?|excerpts?|passages?|information|content|they|it)\b.*"
    r"\b(do|does|did)(n't| not) (specify|state|mention|contain|include|say|provide|indicate|cover|address|disclose"
    r"|list|give|name|identify|describe|discuss)\b",
    re.IGNORECASE,
)
_HEDGE_RE = re.compile(
    r"\b(definitively|definitely|exactly|precisely|conclusively|fully|completely|certainty|for sure)\b", re.IGNORECASE
)
_NUMBER_RE = re.compile(
    r"\d|\b(ten|eleven|twelve|(thir|four|fif|six|seven|eigh|nine)teen|(twen|thir|for|fif|six|seven|eigh|nine)ty"
    r"|hundred|thousand|million|billion|percent)\b",
    re.IGNORECASE,
)
# Words that start another statement inside a refusal: "I don't know why AWS hosts it".
_FURTHER_STATEMENT_RE = re.compile(
    r"\b(why|because|even (if|though|when)|since|while|whereas|whose|unless|until|except|besides|beyond|apart from|other than|only|just"
    r"|as(?! (to|of|such)\b)"
    r"|that(?! (would |could |can |might |directly |clearly )?"
    r"(answers?|address(es)?|specif(y|ies)|indicates?|mentions?|states?|covers?|describes?|explains?|question|topic|info|information|details?|data)\b|$))\b",
    re.IGNORECASE,
)
# Before "no information": "there is", "I have", "the documents contain", but not "AWS hosts it with".
_LEADS_TO_NO_RE = re.compile(
    r"\b(there's|is|are|was|were|has|have|had|contains?|provides?|gives?|includes?|offers?|finds?|found|see)$",
    re.IGNORECASE,
)
_STATEMENT_BEFORE_RE = re.compile(
    r"\b(which|where|who|states?|says?|names?|mentions?|shows?|indicates?|confirms?)\b", re.IGNORECASE
)
_SORRY_RE = re.compile(r"^((i'm|i am|we are|we're) )?(very |so )?sorry( about that)?$|^unfortunately$", re.IGNORECASE)
_NEXT_STEP_RE = re.compile(
    r"^(please |feel free to |you (may|could|can|should) )(contact|consult|ask|check|provide|share|upload|refer to"
    r"|reach out to|let me know|rephrase|clarify|try)\b|^let me know\b",
    re.IGNORECASE,
)
# "Based on the documents, ..." or "..., the date": no statement of its own. The whole
# clause must fit, because "In practice handlers earn six figures" starts the same way.
_SOURCE_WORDS = (
    r"(the|this|that|these|those|your|my|you|have|any|all|of|and|or|provided|given|available|supplied|uploaded|retrieved|attached"
    r"|above|relevant|current|documents?|documentation|context|texts?|sources?|files?|materials?|excerpts?|passages?"
    r"|information|contents?|knowledge|base|search|results?|data|store)"
)
# More words can name the source: "the insurance documents", "the Claims Handling Guide". A claim
# needs a place, a subject and a verb: "in the contract AWS stores data", "in practice AXA policies".
_SOURCE_NAME_WORD = r"((?!(is|are|was|were|be|has|have|had|it|they|we|he|she|i)\b)[\w&-]+ )"
_DETERMINER = (
    r"((the|your|our|my|all|any) )((provided|given|available|supplied|uploaded|retrieved|attached|relevant|current) )?"
)
_SOURCE_NOUN = (
    r"(documents?|documentation|context|texts?|sources?|files?|materials?|excerpts?|passages?|information|contents?"
    r"|contracts?|agreements?|polic(y|ies)|guides?|handbooks?|manuals?|reports?)"
    r"( (you )?(provided|given|available|supplied|uploaded|have))?"
)
_FRAGMENT_RE = re.compile(
    rf"^(based on|according to|in|from|within|for|about)( {_SOURCE_WORDS})+$"
    rf"|^(based on|according to) ({_DETERMINER}{_SOURCE_NAME_WORD}{{0,2}}|{_SOURCE_NAME_WORD}?){_SOURCE_NOUN}$"
    rf"|^(in|from|within) {_DETERMINER}{_SOURCE_NAME_WORD}?{_SOURCE_NOUN}$"
    r"|^in (fact|short|summary|conclusion|general|this case)$"
    r"|^(regarding|concerning|about|for|or|nor) (the|a|an|any|this|that|your|its|their) [\w'-]+$"
    r"|^(the|a|an|any|its|their) [\w'-]+$",
    re.IGNORECASE,
)
_CLAUSE_RE = re.compile(
    r"[.!?;:\n()\[\]]+(?:\s+|$)|\s*[(\[\u2013\u2014]\s*|\s-\s|,\s+|"
    r"[,\s]+(?:and|but|however|although|though|nevertheless|yet|still)\b[,\s]*",
    re.IGNORECASE,
)

# Extensions that make a reference name one file. "report.v2" has none of them.
_DOCUMENT_EXTENSIONS = frozenset(
    "md markdown txt pdf doc docx ppt pptx xls xlsx csv tsv html htm json xml rtf odt yaml yml rst".split()
)
_PLACEHOLDER_TITLE = "Source"  # sent by the backend if the provider names no source


def _normalize(text: str | None) -> str:
    if not text:
        return ""
    text = text.lower()
    text = re.sub(r"[^a-z0-9\s]", " ", text)
    tokens = [t for t in text.split() if t and t not in ARTICLES]
    return " ".join(tokens)


def em_f1(pred: str, gold: Optional[str], aliases: Optional[Iterable[str]] = None) -> tuple[float, float]:
    """
    Exact Match and token-level F1 for answerable questions.
    If gold is None/empty, returns (0.0, 0.0).
    """
    if not gold:
        return 0.0, 0.0
    golds = [gold] + list(aliases or [])
    norm_pred = _normalize(pred)
    em = 0.0
    best_f1 = 0.0
    for g in golds:
        norm_gold = _normalize(g)
        if not norm_gold and not norm_pred:
            return 1.0, 1.0
        if norm_pred == norm_gold:
            em = 1.0
        pred_tokens = norm_pred.split()
        gold_tokens = norm_gold.split()
        if not gold_tokens or not pred_tokens:
            f1 = 1.0 if norm_pred == norm_gold else 0.0
        else:
            common = set(pred_tokens) & set(gold_tokens)
            tp = sum(min(pred_tokens.count(t), gold_tokens.count(t)) for t in common)
            if tp == 0:
                f1 = 0.0
            else:
                precision = tp / len(pred_tokens)
                recall = tp / len(gold_tokens)
                f1 = 2 * precision * recall / (precision + recall)
        best_f1 = max(best_f1, f1)
    return em, best_f1


def classify_refusal(text: str) -> str:
    """
    Return "refusal", "answer" or "unclear".

    Every clause of a refusal must say that the answer is missing, or say nothing about
    the topic: an apology, a next step, an introduction. Anything else next to a refusal
    makes it "unclear", which scores nothing and needs a human look. When in doubt this
    prefers "unclear" to a wrong "refusal".
    """
    refused = doubtful = False
    text = re.sub(r"[^\S\n]+", " ", (text or "").replace("\u2019", "'"))  # a line break separates clauses
    for clause in _CLAUSE_RE.split(text):
        clause = (clause or "").strip(" ,.\"'*_-")
        if not clause:
            continue
        if refusal := _REFUSAL_RE.search(clause):
            refused = True
            before = clause[: refusal.start()].strip()
            leads_to_no = not before or bool(_LEADS_TO_NO_RE.search(before))
            doubtful = (
                doubtful
                or bool(_HEDGE_RE.search(clause) or _FURTHER_STATEMENT_RE.search(clause))
                or bool(_STATEMENT_BEFORE_RE.search(before))
                or (refusal.group().lower().startswith("no ") and not leads_to_no)
            )
        elif _NEXT_STEP_RE.search(clause):
            doubtful = doubtful or bool(_FURTHER_STATEMENT_RE.search(clause))
        elif not (_SORRY_RE.search(clause) or _FRAGMENT_RE.search(clause)):
            doubtful = True
        doubtful = doubtful or bool(_NUMBER_RE.search(clause))
    if not refused:
        return "answer"
    return "unclear" if doubtful else "refusal"


def refusal_ok(pred: str, unanswerable: bool) -> Optional[int]:
    if not unanswerable:
        return None
    return 1 if classify_refusal(pred) == "refusal" else 0


def extract_gold_doc_ids(rec: dict) -> list[str]:
    if rec.get("gold_docs"):
        return list(rec["gold_docs"])
    supp = rec.get("supporting_docs") or []
    return [d["doc_id"] for d in supp if isinstance(d, dict) and d.get("doc_id")]


class StoredDocument(NamedTuple):
    """A document of the queried store: its ID and the names it can be cited by."""

    id: int
    names: tuple[str, ...]


class CitationScore(NamedTuple):
    hit: Optional[int]  # 1 if any gold document is cited; None without gold documents
    recall: Optional[float]  # share of the gold documents that are cited
    documents: list[Optional[int]]  # per citation: the document it names, if that is certain
    reasons: list[str]  # per citation: "resolved" or why it names no single document


def _normalize_path(name: Any) -> str:
    path = unicodedata.normalize("NFC", str(name)).strip().replace("\\", "/")
    return re.sub(r"^(\./)+", "", path).rstrip("/").lower()


def _split_extension(filename: str) -> tuple[str, str]:
    stem, dot, extension = filename.rpartition(".")
    return (stem, extension) if stem and dot else (filename, "")


def _names_a_file(reference: str, inventory: Iterable[StoredDocument]) -> bool:
    """
    Whether a title is meant as a file name, and not as free text such as "Section A.B".

    It is if it has a document extension, also before another one ("policy.md.bak"), or
    if it is a path to a document of the store in another folder ("beta/policy").
    """
    filename = _normalize_path(reference).rsplit("/", 1)[-1]
    if _DOCUMENT_EXTENSIONS.intersection(filename.split(".")[1:]):
        return True
    return filename != _normalize_path(reference) and bool(_matching_documents(filename, inventory))


def _matching_documents(reference: Any, inventory: Iterable[StoredDocument]) -> set[int]:
    """
    Every document a reference can mean, ignoring case and Unicode form.

    A reference with a folder must be the full path. Without a folder the file name
    decides. Only a reference without a document extension may leave the extension out.
    """
    ref = _normalize_path(reference)
    may_omit_extension = _split_extension(ref)[1] not in _DOCUMENT_EXTENSIONS
    matches = set()
    for document in inventory:
        for name in document.names:
            path = _normalize_path(name)
            candidate = path if "/" in ref else path.rsplit("/", 1)[-1]
            if ref and (candidate == ref or (may_omit_extension and _split_extension(candidate)[0] == ref)):
                matches.add(document.id)
    return matches


def resolve_gold_document(reference: Any, inventory: Sequence[StoredDocument], docs_path: str = "") -> set[int]:
    """Documents a gold reference can mean. A full path, also below `docs_path`, wins over a file name."""
    ref = _normalize_path(reference)
    prefix = f"{_normalize_path(docs_path).rstrip('/')}/" if docs_path else ""
    exact = {
        d.id for d in inventory for name in d.names if ref in (_normalize_path(name), prefix + _normalize_path(name))
    }
    return exact or _matching_documents(reference, inventory)


def _is_end_of(reference: Any, name: str) -> bool:
    """Whether a document name ends with a reference, by whole folders and without regard to case."""
    ref, path = _normalize_path(reference), _normalize_path(name)
    end = "/".join(path.split("/")[-len(ref.split("/")) :])
    return end == ref or (_split_extension(ref)[1] not in _DOCUMENT_EXTENSIONS and _split_extension(end)[0] == ref)


def _may_be_another(citation: Mapping[str, Any], document_id: int, inventory: Iterable[StoredDocument]) -> bool:
    """
    Whether the backend shortened a field in a way that hides a contradiction.

    It leaves out folders that are internal or unknown to it. What is left of the field then
    fits every document whose path ends with it. If nothing is left, it could fit any. A
    replaced title is taken from the URI, so it does not confirm the URI.
    """
    if citation.get("titleReplaced"):
        return True
    for key in citation.get("shortened") or ():
        rest = citation.get(key) or (citation.get("filename") if key == "uri" else None)
        if not rest or rest == _PLACEHOLDER_TITLE:
            return True
        if any(d.id != document_id and any(_is_end_of(rest, name) for name in d.names) for d in inventory):
            return True
    return False


def _resolve_citation(
    citation: Mapping[str, Any], inventory: Sequence[StoredDocument], store_id: int
) -> tuple[Optional[int], str]:
    if citation.get("sourceType") == "web":
        return None, "web_source"
    if "storeId" in citation and citation["storeId"] != store_id:
        return None, "foreign_store"
    candidates: list[set[int]] = []
    for key in ("doc_id", "documentId"):
        value = citation.get(key)
        if value in (None, ""):
            continue
        if str(value).isdecimal():
            candidates.append({d.id for d in inventory if d.id == int(str(value))})
        else:
            candidates.append(_matching_documents(value, inventory))
    for key in ("uri", "filename"):
        value = citation.get(key)
        if value and "://" not in str(value):  # an opaque address names no document
            candidates.append(_matching_documents(value, inventory))
    title = citation.get("title")
    if title and title != _PLACEHOLDER_TITLE and "://" not in str(title):
        matches = _matching_documents(title, inventory)
        # A title that names no file, such as "Quarterly report", is only a description.
        if matches or not candidates or _names_a_file(title, inventory):
            candidates.append(matches)
    if not candidates:
        return None, "no_reference"
    documents = set.intersection(*candidates)
    if len(documents) == 1:
        document = documents.pop()
        if _may_be_another(citation, document, inventory):
            return None, "shortened_reference"
        return document, "resolved"
    if documents:
        return None, "ambiguous"
    return None, "contradictory" if any(candidates) else "unknown_document"


def score_citations(
    citations: Iterable[Mapping[str, Any]],
    gold_ids: Iterable[int],
    inventory: Sequence[StoredDocument],
    store_id: int,
) -> CitationScore:
    """
    Score citations against the gold documents of one question.

    A citation counts only if all of its references together leave exactly one document
    of the queried store. `sourceId` is ignored: the backend sends a position ("cit-0").
    """
    resolved = [_resolve_citation(c, inventory, store_id) for c in citations]
    documents = [document for document, _reason in resolved]
    reasons = [reason for _document, reason in resolved]
    gold = set(gold_ids)
    if not gold:
        return CitationScore(None, None, documents, reasons)
    found = gold.intersection(d for d in documents if d is not None)
    return CitationScore(1 if found else 0, len(found) / len(gold), documents, reasons)


def mean(values: list[float]) -> float:
    return float(statistics.mean(values)) if values else 0.0


def p95(values: list[float]) -> float:
    if not values:
        return 0.0
    vals = sorted(values)
    k = (len(vals) - 1) * 0.95
    f = math.floor(k)
    c = math.ceil(k)
    if f == c:
        return vals[int(k)]
    return vals[f] + (vals[c] - vals[f]) * (k - f)
