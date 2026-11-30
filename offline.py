"""Offline evaluation of traces that already exist (LLM judges + optional checks).

Sources:
  * arize_kit offline span files (`reports/spans.jsonl`)
  * Arize trace exports (CSV / Parquet / JSONL with `context.span_id`,
    `attributes.input.value`, `attributes.output.value`, ...)
  * plain JSONL: {"span_id", "output", "source"?, "reference"?}

Trace payloads are already PII-redacted; judges redact again defensively.
Verdicts are uploaded to Arize against the original span ids.
"""


import csv
import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable

from .evals import EvalResult, aggregate
from .evals.judges import JudgeTask
from .monitor import Monitor
from .runner import write_report


@dataclass
class TraceRecord:
    span_id: str
    output: Any
    source: str | None = None
    reference: Any = None
    name: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)


def _maybe_json(value: Any) -> Any:
    if isinstance(value, str) and value[:1] in "{[":
        try:
            return json.loads(value)
        except json.JSONDecodeError:
            return value
    return value


def _norm_span_id(value: Any) -> str:
    s = str(value or "")
    return s[2:] if s.startswith("0x") else s


def _from_flat(row: dict[str, Any], input_attr: str, output_attr: str) -> TraceRecord | None:
    """Arize export rows and plain JSONL records."""
    span_id = row.get("context.span_id") or row.get("span_id")
    if not span_id:
        return None
    output = row.get("output", row.get(f"attributes.{output_attr}", row.get(output_attr)))
    source = row.get("source", row.get(f"attributes.{input_attr}", row.get(input_attr)))
    parent = row.get("parent_id")
    return TraceRecord(_norm_span_id(span_id), _maybe_json(output),
                       source if isinstance(source, str) else (json.dumps(source) if source else None),
                       _maybe_json(row.get("reference")), row.get("name"),
                       {"is_root": parent in (None, "", "None") or (isinstance(parent, float) and parent != parent)})


def _from_otel(span: dict[str, Any], input_attr: str, output_attr: str) -> TraceRecord:
    """Spans written by JsonlFileSpanExporter (OTel `to_json` format)."""
    attrs = span.get("attributes") or {}
    return TraceRecord(_norm_span_id((span.get("context") or {}).get("span_id")),
                       _maybe_json(attrs.get(output_attr)), attrs.get(input_attr), None, span.get("name"),
                       {"is_root": span.get("parent_id") is None})


def load_trace_records(path: str | Path, span_name: str | None = None, root_only: bool = True,
                       input_attr: str = "input.value", output_attr: str = "output.value") -> list[TraceRecord]:
    path = Path(path)
    rows: Iterable[dict[str, Any]]
    if path.suffix == ".csv":
        with path.open(newline="", encoding="utf-8") as f:
            rows = [{k: (v if v != "" else None) for k, v in r.items()} for r in csv.DictReader(f)]
    elif path.suffix == ".parquet":
        import pandas as pd
        df = pd.read_parquet(path)
        rows = df.astype(object).where(df.notna(), None).to_dict(orient="records")
    else:
        rows = (json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip())

    records: list[TraceRecord] = []
    for row in rows:
        rec = _from_otel(row, input_attr, output_attr) if "context" in row and "attributes" in row \
            else _from_flat(row, input_attr, output_attr)
        if rec is None or rec.output in (None, ""):
            continue
        if span_name and rec.name != span_name:
            continue
        if root_only and not rec.metadata.get("is_root", True):
            continue
        records.append(rec)
    return records


def attach_references(records: list[TraceRecord], references_path: str | Path) -> list[TraceRecord]:
    """JSONL lines {"span_id": ..., "reference": {...}} — e.g. labels collected later."""
    refs: dict[str, Any] = {}
    for line in Path(references_path).read_text(encoding="utf-8").splitlines():
        if line.strip():
            d = json.loads(line)
            refs[_norm_span_id(d["span_id"])] = d["reference"]
    for r in records:
        if r.span_id in refs:
            r.reference = refs[r.span_id]
    return records


def evaluate_traces(monitor: Monitor, records: list[TraceRecord], judge_names: Iterable[str] | None = None,
                    include_checks: bool = False, upload: bool = True,
                    report_dir: str | Path | None = None) -> tuple[list[EvalResult], dict]:
    """Runs offline LLM judges (and optionally checks/golden comparisons) over existing traces."""
    evaluator = monitor.evaluator
    results: list[EvalResult] = []
    tasks: list[JudgeTask] = []
    for rec in records:
        source = evaluator.resolve_source(rec.output, rec.source)
        if include_checks:
            result = evaluator.evaluate(rec.output, rec.reference, source, rec.span_id)
        else:
            result = EvalResult(record_id=rec.span_id)
        results.append(result)
        known = monitor.redactor.known_values(rec.output, rec.reference) if monitor.redactor.enabled else set()
        tasks.append(JudgeTask(rec.output, source, rec.reference, list(known)))

    evaluator.apply_judges(results, tasks, "offline", judge_names)
    if upload:
        for rec, result in zip(records, results):
            monitor.queue_evaluation(rec.span_id, result)
        rows = monitor.flush()
    else:
        from .arize_logger import evaluation_rows
        rows = evaluation_rows([(rec.span_id, r) for rec, r in zip(records, results)], monitor.redactor)
    summary = aggregate(results)
    if report_dir:
        write_report(report_dir, summary, rows)
    return results, summary
