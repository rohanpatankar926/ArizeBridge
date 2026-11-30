

from typing import Any, Callable, Iterable

from ..config import EvaluationConfig
from .checks import CHECKS
from .comparators import COMPARATORS, CompareContext, prf
from .judges import JudgeRunner, JudgeTask, LLMJudge
from .normalize import get_path
from .results import CheckResult, EvalResult


class Evaluator:
    """Runs golden-vs-actual field comparisons (when a reference is given),
    reference-free checks (always) and LLM judges (when requested) according to
    the evaluation config."""

    def __init__(self, config: EvaluationConfig, is_pii: Callable[[str], bool] = lambda _: False,
                 redactor: Any = None):
        self.config = config
        self.is_pii = is_pii
        self.redactor = redactor
        names = [j.name for j in config.judges]
        if len(names) != len(set(names)):
            raise ValueError(f"duplicate judge names: {names}")
        self.judge_runner = JudgeRunner(
            [LLMJudge(spec, config.judge_client) for spec in config.judges],
            redactor, config.judge_max_workers)
        for name, spec in config.fields.items():
            if spec.type not in COMPARATORS:
                raise ValueError(f"field '{name}': unknown comparator '{spec.type}'; available: {sorted(COMPARATORS)}")
        for c in config.checks:
            if c.get("type") not in CHECKS:
                raise ValueError(f"unknown check type {c.get('type')!r}; available: {sorted(CHECKS)}")
        self._ctx = CompareContext(config.fuzzy_threshold, config.entity_match_threshold,
                                   config.company_suffixes, is_pii)

    def resolve_source(self, output: Any, source: str | None) -> str | None:
        if source is None and self.config.source_field:
            candidate = get_path(output or {}, self.config.source_field)
            source = candidate if isinstance(candidate, str) else None
        return source

    def evaluate(self, output: Any, reference: Any = None, source: str | None = None,
                 record_id: str | None = None, judges: str | None = None,
                 known_values: Iterable[str] = ()) -> EvalResult:
        """`judges`: None (skip), "online" or "offline" — runs judges whose `run_on` matches."""
        result = EvalResult(record_id=record_id)
        source = self.resolve_source(output, source)

        if reference is not None and self.config.fields:
            for name, spec in self.config.fields.items():
                result.fields[name] = COMPARATORS[spec.type](
                    name, spec, get_path(reference, name), get_path(output or {}, name), self._ctx)
            total_w = sum(f.weight for f in result.fields.values()) or 1.0
            result.strict_score = sum(f.strict * f.weight for f in result.fields.values()) / total_w
            result.lenient_score = sum(f.lenient * f.weight for f in result.fields.values()) / total_w
            result.perfect = all(f.strict == 1.0 for f in result.fields.values())

        for cfg in self.config.checks:
            try:
                cr = CHECKS[cfg["type"]](cfg, output, source, reference, self.is_pii)
            except Exception as exc:
                cr = CheckResult(cfg.get("name") or cfg["type"], False, 0.0, f"check error: {type(exc).__name__}")
            result.checks[cr.name] = cr
        weighted = [(c.score, c.weight) for c in result.checks.values() if c.weight > 0]
        if weighted:
            result.check_score = sum(s * w for s, w in weighted) / sum(w for _, w in weighted)

        self._finalize(result)
        if judges:
            self.apply_judges([result], [JudgeTask(output, source, reference, list(known_values))], judges)
        return result

    def apply_judges(self, results: list[EvalResult], tasks: list[JudgeTask], mode: str = "offline",
                     names: Iterable[str] | None = None) -> list[EvalResult]:
        """Runs judges for many records concurrently and merges verdicts into `results`."""
        verdicts = self.judge_runner.run(tasks, mode, names)
        for result, judged in zip(results, verdicts):
            result.judges.update(judged)
            self._finalize(result)
        return results

    def _finalize(self, result: EvalResult) -> None:
        scored = [(j.score, j.weight) for j in result.judges.values() if j.error is None and j.score is not None]
        result.judge_score = sum(s * w for s, w in scored) / sum(w for _, w in scored) if scored else None
        result.passed = (
            all(c.passed for c in result.checks.values())
            and all(j.passed for j in result.judges.values() if j.error is None)
            and (result.lenient_score is None or result.lenient_score >= self.config.pass_threshold)
        )


def aggregate(results: list[EvalResult]) -> dict[str, Any]:
    n = len(results)
    if not n:
        return {"records": 0}
    with_ref = [r for r in results if r.has_reference]
    summary: dict[str, Any] = {
        "records": n,
        "pass_rate": sum(r.passed for r in results) / n,
        "records_with_reference": len(with_ref),
    }
    if with_ref:
        m = len(with_ref)
        summary.update(
            perfect_records=sum(bool(r.perfect) for r in with_ref),
            perfect_rate=sum(bool(r.perfect) for r in with_ref) / m,
            mean_strict_score=sum(r.strict_score for r in with_ref) / m,
            mean_lenient_score=sum(r.lenient_score for r in with_ref) / m,
            fields={},
        )
        for name in with_ref[0].fields:
            frs = [r.fields[name] for r in with_ref if name in r.fields]
            entry: dict[str, Any] = {
                "strict_accuracy": sum(f.strict == 1.0 for f in frs) / len(frs),
                "mean_strict": sum(f.strict for f in frs) / len(frs),
                "mean_lenient": sum(f.lenient for f in frs) / len(frs),
            }
            if any(f.metrics for f in frs):
                tp, nr, no = sum(f.tp for f in frs), sum(f.n_reference for f in frs), sum(f.n_output for f in frs)
                entry.update(zip(("micro_precision", "micro_recall", "micro_f1"), prf(tp, nr, no)))
                for key in frs[0].metrics:
                    entry[f"mean_{key}"] = sum(f.metrics.get(key, 0) for f in frs) / len(frs)
            summary["fields"][name] = entry
    checks: dict[str, list] = {}
    for r in results:
        for c in r.checks.values():
            checks.setdefault(c.name, []).append(c)
    if checks:
        summary["checks"] = {k: {"pass_rate": sum(c.passed for c in v) / len(v),
                                 "mean_score": sum(c.score for c in v) / len(v)} for k, v in checks.items()}
    judged: dict[str, list] = {}
    for r in results:
        for j in r.judges.values():
            judged.setdefault(j.name, []).append(j)
    if judged:
        summary["judges"] = {}
        for name, js in judged.items():
            ok = [j for j in js if j.error is None]
            scores = [j.score for j in ok if j.score is not None]
            labels: dict[str, int] = {}
            for j in js:
                labels[j.label] = labels.get(j.label, 0) + 1
            summary["judges"][name] = {
                "judged": len(js),
                "errors": len(js) - len(ok),
                "pass_rate": sum(j.passed for j in ok) / len(ok) if ok else None,
                "mean_score": sum(scores) / len(scores) if scores else None,
                "labels": labels,
                "prompt_tokens": sum(int(j.usage.get("prompt_tokens", 0) or 0) for j in js),
                "completion_tokens": sum(int(j.usage.get("completion_tokens", 0) or 0) for j in js),
            }
    return summary
