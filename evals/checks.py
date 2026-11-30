"""Reference-free checks for production data (no golden labels needed).

Configured as a list of dicts, e.g.
    - {type: required, fields: [email, experience]}
    - {type: grounded, fields: [email, "skills[]", "experience[].company"]}
    - {type: regex, field: email, pattern: "^[^@]+@[^@]+$"}
    - {type: range, field: match_score, min: 0, max: 1}
    - {type: python, function: "my_pkg.evals:my_check"}
Register new types with `@register_check("name")`.
"""


import importlib
import re
from typing import Any, Callable

from .normalize import get_path, is_empty, norm_date, norm_text
from .results import CheckResult

CheckFn = Callable[[dict, Any, str | None, Any, Callable[[str], bool]], CheckResult]
CHECKS: dict[str, CheckFn] = {}


def register_check(name: str):
    def deco(fn: CheckFn) -> CheckFn:
        CHECKS[name] = fn
        return fn
    return deco


def _name(cfg: dict, default: str) -> str:
    return cfg.get("name") or default


def _values(output: Any, path: str) -> list[Any]:
    v = get_path(output, path)
    if v is None:
        return []
    return v if isinstance(v, list) else [v]


def _leaf(path: str) -> str:
    return re.split(r"[.\[\]]+", path.strip(".[]"))[-1]


@register_check("required")
def check_required(cfg, output, source, reference, is_pii) -> CheckResult:
    fields = cfg["fields"]
    missing = [f for f in fields if is_empty(get_path(output, f))]
    score = 1 - len(missing) / len(fields) if fields else 1.0
    return CheckResult(_name(cfg, "required_fields"), not missing, score,
                       f"missing={missing}" if missing else "all required fields present", cfg.get("weight", 1.0))


@register_check("grounded")
def check_grounded(cfg, output, source, reference, is_pii) -> CheckResult:
    """Every extracted value must appear in the source text (hallucination check)."""
    name = _name(cfg, "grounded")
    if not source:
        return CheckResult(name, True, 1.0, "skipped: no source text", 0.0)
    src = norm_text(source)
    src_digits = re.sub(r"\D", "", source)
    total, ungrounded = 0, []
    for path in cfg["fields"]:
        for v in _values(output, path):
            if is_empty(v) or isinstance(v, (dict, list)):
                continue
            total += 1
            nv = norm_text(v)
            digits = re.sub(r"\D", "", str(v))
            ok = (nv and nv in src) or (len(digits) >= 7 and digits[-7:] in src_digits) or \
                 (norm_date(v) == "present" and re.search(r"(?i)present|current|now|heute", source))
            if not ok:
                ungrounded.append("<withheld>" if is_pii(_leaf(path)) else str(v))
    score = 1 - len(ungrounded) / total if total else 1.0
    threshold = cfg.get("min_score", 1.0)
    return CheckResult(name, score >= threshold, score,
                       f"{total - len(ungrounded)}/{total} values grounded; ungrounded={ungrounded[:10]}",
                       cfg.get("weight", 1.0))


@register_check("regex")
def check_regex(cfg, output, source, reference, is_pii) -> CheckResult:
    pattern = re.compile(cfg["pattern"])
    values = [v for v in _values(output, cfg["field"]) if not is_empty(v)]
    bad = [v for v in values if not pattern.search(str(v))]
    score = 1 - len(bad) / len(values) if values else 1.0
    shown = "<withheld>" if is_pii(_leaf(cfg["field"])) else bad[:5]
    return CheckResult(_name(cfg, f"format_{_leaf(cfg['field'])}"), not bad, score,
                       f"{len(bad)} invalid values: {shown}" if bad else "valid format", cfg.get("weight", 1.0))


@register_check("range")
def check_range(cfg, output, source, reference, is_pii) -> CheckResult:
    lo, hi = cfg.get("min", float("-inf")), cfg.get("max", float("inf"))
    values = _values(output, cfg["field"])
    bad = []
    for v in values:
        try:
            if not lo <= float(v) <= hi:
                bad.append(v)
        except (TypeError, ValueError):
            bad.append(v)
    score = 1 - len(bad) / len(values) if values else 1.0
    return CheckResult(_name(cfg, f"range_{_leaf(cfg['field'])}"), not bad, score,
                       f"out of [{lo}, {hi}]: {bad[:5]}" if bad else "in range", cfg.get("weight", 1.0))


@register_check("enum")
def check_enum(cfg, output, source, reference, is_pii) -> CheckResult:
    allowed = {norm_text(a) for a in cfg["values"]}
    values = [v for v in _values(output, cfg["field"]) if not is_empty(v)]
    bad = [v for v in values if norm_text(v) not in allowed]
    score = 1 - len(bad) / len(values) if values else 1.0
    return CheckResult(_name(cfg, f"enum_{_leaf(cfg['field'])}"), not bad, score,
                       f"unexpected values: {bad[:5]}" if bad else "all values allowed", cfg.get("weight", 1.0))


@register_check("count")
def check_count(cfg, output, source, reference, is_pii) -> CheckResult:
    v = get_path(output, cfg["field"])
    n = len(v) if isinstance(v, (list, dict, str)) else (0 if v is None else 1)
    lo, hi = cfg.get("min", 0), cfg.get("max", float("inf"))
    ok = lo <= n <= hi
    return CheckResult(_name(cfg, f"count_{_leaf(cfg['field'])}"), ok, 1.0 if ok else 0.0,
                       f"count={n}, expected [{lo}, {hi}]", cfg.get("weight", 1.0))


@register_check("date_order")
def check_date_order(cfg, output, source, reference, is_pii) -> CheckResult:
    items = get_path(output, cfg["field"]) or []
    start, end = cfg.get("start_key", "start_date"), cfg.get("end_key", "end_date")
    bad = 0
    for it in items:
        s, e = norm_date(it.get(start)), norm_date(it.get(end))
        if s and e and e != "present" and s != "present" and s > e:
            bad += 1
        if s == "present":
            bad += 1
    score = 1 - bad / len(items) if items else 1.0
    return CheckResult(_name(cfg, f"date_order_{_leaf(cfg['field'])}"), bad == 0, score,
                       f"{bad}/{len(items)} entries with invalid date order", cfg.get("weight", 1.0))


@register_check("source_coverage")
def check_source_coverage(cfg, output, source, reference, is_pii) -> CheckResult:
    """Compares how many items the source suggests (regex count) vs. how many were
    extracted, e.g. date ranges in a resume vs. experience entries."""
    name = _name(cfg, f"coverage_{_leaf(cfg['field'])}")
    if not source:
        return CheckResult(name, True, 1.0, "skipped: no source text", 0.0)
    expected = len(re.findall(cfg["pattern"], source, re.IGNORECASE | re.MULTILINE))
    v = get_path(output, cfg["field"])
    got = len(v) if isinstance(v, list) else 0
    score = min(got / expected, 1.0) if expected else 1.0
    return CheckResult(name, got >= expected, score, f"extracted {got}, source suggests {expected}",
                       cfg.get("weight", 1.0))


@register_check("python")
def check_python(cfg, output, source, reference, is_pii) -> CheckResult:
    mod, fn = cfg["function"].split(":")
    result = getattr(importlib.import_module(mod), fn)(output=output, source=source, reference=reference,
                                                       **cfg.get("params", {}))
    name = _name(cfg, fn)
    if isinstance(result, CheckResult):
        return result
    if isinstance(result, bool):
        return CheckResult(name, result, float(result), "", cfg.get("weight", 1.0))
    if isinstance(result, (int, float)):
        return CheckResult(name, result >= cfg.get("min_score", 1.0), float(result), "", cfg.get("weight", 1.0))
    passed, explanation = result
    return CheckResult(name, bool(passed), float(passed), explanation, cfg.get("weight", 1.0))
