"""Golden-vs-actual comparators. Register your own with `@register_comparator("name")`;
the function receives (name, spec, reference, output, ctx) and returns a FieldResult."""


import math
from dataclasses import dataclass
from typing import Any, Callable

from ..config import FieldSpec
from .normalize import is_empty, norm_date, norm_phone, norm_text, similarity
from .results import FieldResult


@dataclass
class CompareContext:
    fuzzy_threshold: float
    entity_match_threshold: float
    drop_words: list[str]
    is_pii: Callable[[str], bool]


Comparator = Callable[[str, FieldSpec, Any, Any, CompareContext], FieldResult]
COMPARATORS: dict[str, Comparator] = {}


def register_comparator(name: str):
    def deco(fn: Comparator) -> Comparator:
        COMPARATORS[name] = fn
        return fn
    return deco


def label_for(strict: float, lenient: float, ref_empty: bool, out_empty: bool) -> str:
    if strict == 1.0:
        return "correct"
    if not ref_empty and out_empty:
        return "missing"
    if ref_empty and not out_empty:
        return "hallucinated"
    return "partial" if lenient > 0 else "incorrect"


def prf(tp: int, n_ref: int, n_out: int) -> tuple[float, float, float]:
    p = tp / n_out if n_out else (1.0 if n_ref == 0 else 0.0)
    r = tp / n_ref if n_ref else (1.0 if n_out == 0 else 0.0)
    return p, r, (2 * p * r / (p + r) if p + r else 0.0)


def scalar_similarity(kind: str, ref: Any, out: Any, ctx: CompareContext, spec: FieldSpec | None = None) -> tuple[float, float]:
    if kind == "date":
        a, b = norm_date(ref), norm_date(out)
        if a == b:
            return 1.0, 1.0
        return 0.0, 0.5 if a[:4] and a[:4] == b[:4] else 0.0
    if kind == "email":
        same = str(ref or "").strip().lower() == str(out or "").strip().lower()
        return float(same), float(same)
    if kind == "phone":
        same = norm_phone(ref) == norm_phone(out)
        return float(same), float(same)
    if kind == "exact":
        same = ref == out or norm_text(ref) == norm_text(out)
        return float(same), float(same)
    if kind == "number":
        try:
            a, b = float(ref), float(out)
        except (TypeError, ValueError):
            return 0.0, 0.0
        tol = spec.tolerance if spec else 0.0
        diff = abs(a - b)
        if diff <= tol:
            return 1.0, 1.0
        scale = max(abs(a), 1e-9)
        return 0.0, max(0.0, 1.0 - diff / scale)
    a, b = norm_text(ref, ctx.drop_words), norm_text(out, ctx.drop_words)
    if a == b:
        return 1.0, 1.0
    if not a or not b:
        return 0.0, 0.0
    r = similarity(a, b)
    return 0.0, r if r >= ctx.fuzzy_threshold else 0.0


def _scalar(kind: str):
    def compare(name: str, spec: FieldSpec, ref: Any, out: Any, ctx: CompareContext) -> FieldResult:
        r_empty, o_empty = is_empty(ref), is_empty(out)
        if r_empty and o_empty:
            return FieldResult(name, 1.0, 1.0, "correct", "both empty", spec.weight)
        strict, lenient = scalar_similarity(kind, ref, out, ctx, spec)
        label = label_for(strict, lenient, r_empty, o_empty)
        pii = spec.pii if spec.pii is not None else ctx.is_pii(name)
        expl = f"{label} (values withheld: PII)" if pii else f"{label}: expected={ref!r} actual={out!r}"
        return FieldResult(name, strict, lenient, label, expl, spec.weight)
    return compare


for _kind in ("text", "exact", "email", "phone", "date", "number"):
    register_comparator(_kind)(_scalar(_kind))


@register_comparator("set")
def compare_set(name: str, spec: FieldSpec, ref: Any, out: Any, ctx: CompareContext) -> FieldResult:
    def norm(x: Any) -> str:
        n = norm_text(x)
        return spec.aliases.get(n, n)

    rs = {norm(x) for x in (ref or []) if not is_empty(x)}
    os_ = {norm(x) for x in (out or []) if not is_empty(x)}
    exact = rs & os_
    p, r, f = prf(len(exact), len(rs), len(os_))

    rem_out, fuzzy_tp = set(os_ - exact), 0
    for item in sorted(rs - exact):
        best = max(rem_out, key=lambda x: similarity(item, x), default=None)
        if best is not None and similarity(item, best) >= ctx.fuzzy_threshold:
            rem_out.discard(best)
            fuzzy_tp += 1
    lenient = prf(len(exact) + fuzzy_tp, len(rs), len(os_))[2]
    strict = 1.0 if rs == os_ else f
    label = label_for(1.0 if rs == os_ else 0.0, lenient, not rs, not os_)
    pii = spec.pii if spec.pii is not None else ctx.is_pii(name)
    detail = "" if pii else f"; missing={sorted(rs - os_)}; extra={sorted(os_ - rs)}"
    return FieldResult(name, strict, lenient, label, f"{label}: P={p:.2f} R={r:.2f} F1={f:.2f}{detail}",
                       spec.weight, {"precision": p, "recall": r, "f1": f}, len(exact), len(rs), len(os_))


@register_comparator("list")
def compare_entities(name: str, spec: FieldSpec, ref: Any, out: Any, ctx: CompareContext) -> FieldResult:
    """List of objects (experience, education, extracted entities...). Entities are
    paired by best similarity across `spec.keys`, so ordering does not matter."""
    ref, out = list(ref or []), list(out or [])
    if not ref and not out:
        return FieldResult(name, 1.0, 1.0, "correct", "both empty", spec.weight, {"precision": 1, "recall": 1, "f1": 1})
    keys = spec.keys or {k: "text" for k in {k for e in ref + out if isinstance(e, dict) for k in e}}

    def sim(a: dict, b: dict) -> tuple[float, float]:
        pairs = [scalar_similarity(kind, a.get(k), b.get(k), ctx, spec) for k, kind in keys.items()]
        return sum(p[0] for p in pairs) / len(keys), sum(p[1] for p in pairs) / len(keys)

    candidates = sorted(((sim(a, b), i, j) for i, a in enumerate(ref) for j, b in enumerate(out)),
                        key=lambda x: x[0][1], reverse=True)
    used_r, used_o, matches = set(), set(), []
    for (s, l), i, j in candidates:
        if i in used_r or j in used_o or l < ctx.entity_match_threshold:
            continue
        used_r.add(i)
        used_o.add(j)
        matches.append((i, j, s, l))

    denom = max(len(ref), len(out))
    strict = sum(1.0 for *_, s, _ in matches if s == 1.0) / denom
    lenient = sum(l for *_, l in matches) / denom
    p, r, f = prf(len(matches), len(ref), len(out))
    errors: dict[str, int] = {}
    for i, j, *_ in matches:
        for k, kind in keys.items():
            if scalar_similarity(kind, ref[i].get(k), out[j].get(k), ctx, spec)[0] < 1.0:
                errors[k] = errors.get(k, 0) + 1
    label = label_for(strict, lenient, not ref, not out)
    expl = (f"{label}: matched {len(matches)}/{len(ref)} reference entities ({len(out)} predicted); "
            f"fully-correct={round(strict * denom)}; field mismatches={errors or 'none'}")
    return FieldResult(name, strict, lenient, label, expl, spec.weight,
                       {"precision": p, "recall": r, "f1": f}, len(matches), len(ref), len(out))


@register_comparator("ranking")
def compare_ranking(name: str, spec: FieldSpec, ref: Any, out: Any, ctx: CompareContext) -> FieldResult:
    """Ranked lists (search, recommendations, retrieval). `ref` = relevant ids (list) or
    {id: graded_relevance}; `out` = ranked list of ids (or dicts with spec.options['id_key'])."""
    id_key = spec.options.get("id_key", "id")
    ranked = [str(x.get(id_key)) if isinstance(x, dict) else str(x) for x in (out or [])]
    rel = {str(k): float(v) for k, v in ref.items()} if isinstance(ref, dict) else {str(x): 1.0 for x in (ref or [])}
    k = spec.k
    top = ranked[:k]
    hits = [i for i, x in enumerate(top) if rel.get(x, 0) > 0]
    precision = len(hits) / max(len(top), 1) if top else (1.0 if not rel else 0.0)
    recall = len(hits) / len(rel) if rel else 1.0
    mrr = 1.0 / (hits[0] + 1) if hits else (1.0 if not rel else 0.0)
    dcg = sum(rel.get(x, 0) / math.log2(i + 2) for i, x in enumerate(top))
    ideal = sum(v / math.log2(i + 2) for i, v in enumerate(sorted(rel.values(), reverse=True)[:k]))
    ndcg = dcg / ideal if ideal else (1.0 if not top else 0.0)
    strict = 1.0 if ndcg >= 0.999 else 0.0
    label = "correct" if strict else ("partial" if ndcg > 0 else "incorrect")
    expl = f"{label}: P@{k}={precision:.2f} R@{k}={recall:.2f} MRR={mrr:.2f} NDCG@{k}={ndcg:.2f}"
    return FieldResult(name, strict, ndcg, label, expl, spec.weight,
                       {f"precision@{k}": precision, f"recall@{k}": recall, "mrr": mrr, f"ndcg@{k}": ndcg},
                       len(hits), len(rel), len(top))
