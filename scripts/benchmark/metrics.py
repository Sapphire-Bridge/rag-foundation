import math
import re
import statistics
from pathlib import PurePosixPath
from typing import Iterable, Optional, Sequence

ARTICLES = {"a", "an", "the"}
REFUSAL_RE = re.compile(
    r"(i (do not|don't) know|cannot (find|answer)|no answer|no information|not sure|can't find)",
    re.IGNORECASE,
)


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


def is_refusal(text: str) -> bool:
    return bool(REFUSAL_RE.search(text or ""))


def refusal_ok(pred: str, unanswerable: bool) -> Optional[int]:
    if not unanswerable:
        return None
    return 1 if is_refusal(pred) else 0


def extract_gold_doc_ids(rec: dict) -> list[str]:
    if rec.get("gold_docs"):
        return list(rec["gold_docs"])
    supp = rec.get("supporting_docs") or []
    return [d["doc_id"] for d in supp if isinstance(d, dict) and d.get("doc_id")]


def _same_document(candidate: str, gold: str) -> bool:
    """
    Compare two document references, ignoring case.

    The API cites a document by its display name, often without folder or extension,
    while gold IDs are usually paths. A missing folder or extension therefore still
    matches; a different one does not.
    """
    cand = PurePosixPath(candidate.strip().lower().replace("\\", "/"))
    ref = PurePosixPath(gold.strip().lower().replace("\\", "/"))
    if not cand.name or not ref.name:
        return False
    if cand == ref:
        return True
    if len(cand.parts) > 1 and len(ref.parts) > 1:
        return False
    return cand.name == ref.name or cand.name == ref.stem or cand.stem == ref.name


def citation_hit(citations: Iterable[dict], gold_doc_ids: Sequence[str]) -> Optional[int]:
    """
    None if no gold_doc_ids; 1 if any citation matches; else 0.

    Every identifying field is checked. `sourceId` alone is not enough: the backend
    sends a positional ID such as "cit-0" there, and the document name in `title`.
    """
    if not gold_doc_ids:
        return None
    for c in citations or []:
        for key in ("doc_id", "sourceId", "uri", "title", "filename"):
            value = c.get(key)
            if value and any(_same_document(str(value), str(g)) for g in gold_doc_ids):
                return 1
    return 0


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
