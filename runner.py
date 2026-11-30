"""Offline/batch evaluation over a dataset with any task callable."""


import csv
import importlib
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator

from .evals import EvalResult, aggregate
from .evals.judges import JudgeTask
from .monitor import Monitor


@dataclass
class Record:
    id: str
    input: Any
    reference: Any = None
    source: str | None = None
    metadata: dict | None = None


def load_jsonl(path: str | Path) -> Iterator[Record]:
    """Each line: {"id", "input", "reference"?, "source"?, "metadata"?}."""
    with Path(path).open(encoding="utf-8") as f:
        for i, line in enumerate(f):
            if line.strip():
                d = json.loads(line)
                yield Record(str(d.get("id", i)), d["input"], d.get("reference"), d.get("source"), d.get("metadata"))


def load_directory(inputs: str | Path, references: str | Path | None = None,
                   pattern: str = "*.txt") -> Iterator[Record]:
    """inputs/<id>.<ext> paired with references/<id>.json."""
    for p in sorted(Path(inputs).glob(pattern)):
        ref_path = Path(references) / f"{p.stem}.json" if references else None
        ref = json.loads(ref_path.read_text(encoding="utf-8")) if ref_path and ref_path.exists() else None
        text = p.read_text(encoding="utf-8") if p.suffix != ".json" else json.loads(p.read_text(encoding="utf-8"))
        yield Record(p.stem, text, ref, text if isinstance(text, str) else None)


def import_callable(spec: str) -> Callable:
    module, _, attr = spec.partition(":")
    obj: Any = importlib.import_module(module)
    for part in attr.split("."):
        obj = getattr(obj, part)
    return obj


def run_dataset(monitor: Monitor, task: Callable[[Any], Any], records: Iterable[Record],
                span_name: str | None = None, kind: str = "CHAIN", task_kind: str = "TOOL",
                report_dir: str | Path | None = None, judges: bool = False,
                judge_names: Iterable[str] | None = None) -> tuple[list[EvalResult], dict]:
    """With judges=True, offline LLM judges run after the batch (concurrently) and their
    verdicts are uploaded to Arize against each record's root span."""
    span_name = span_name or f"{monitor.config.use_case}_pipeline"
    results: list[EvalResult] = []
    span_ids: list[str] = []
    judge_tasks: list[JudgeTask] = []
    for rec in records:
        with monitor.span(span_name, kind, input=rec.input, known_pii=[rec.reference] if rec.reference else None,
                          attributes={"record.id": rec.id}) as root:
            if rec.metadata:
                root.set_metadata(rec.metadata)
            with monitor.span(getattr(task, "__name__", "task"), task_kind, input=rec.input) as ts:
                output = task(rec.input)
                ts.set_output(output)
            root.set_output(output)
            source = rec.source
            if source is None and not monitor.config.evaluation.source_field and isinstance(rec.input, str):
                source = rec.input
            with monitor.span("evaluate", "EVALUATOR") as es:
                result = monitor.evaluator.evaluate(output, rec.reference, source, rec.id)
                monitor.annotate(es.span, result)
                es.set_output({n: f.explanation for n, f in result.fields.items()} |
                              {f"check:{n}": c.explanation for n, c in result.checks.items()})
            monitor.annotate(root.span, result)
            results.append(result)
            span_ids.append(root.span_id)
            judge_tasks.append(JudgeTask(output, monitor.evaluator.resolve_source(output, source),
                                         rec.reference, list(root.known_pii)))

    if judges:
        monitor.evaluator.apply_judges(results, judge_tasks, "offline", judge_names)
    for span_id, result in zip(span_ids, results):
        monitor.queue_evaluation(span_id, result)
    rows = monitor.flush()
    summary = aggregate(results)
    if report_dir:
        write_report(report_dir, summary, rows)
    return results, summary


def write_report(report_dir: str | Path, summary: dict, rows: list[dict]) -> None:
    out = Path(report_dir)
    out.mkdir(parents=True, exist_ok=True)
    (out / "eval_summary.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")
    if rows:
        keys = sorted({k for r in rows for k in r})
        with (out / "evaluations.csv").open("w", newline="", encoding="utf-8") as f:
            w = csv.DictWriter(f, fieldnames=keys)
            w.writeheader()
            w.writerows(rows)
