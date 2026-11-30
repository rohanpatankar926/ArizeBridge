"""
    python -m arize_kit run    --config cfg.yaml --task pkg.mod:fn --inputs dir [--references dir]
    python -m arize_kit run    --config cfg.yaml --task pkg.mod:fn --dataset data.jsonl
    python -m arize_kit run    ... --judges [--judge faithfulness]          # + offline LLM judges
    python -m arize_kit judge  --config cfg.yaml --traces spans.jsonl|export.csv|export.parquet
                               [--references labels.jsonl] [--span-name NAME] [--judge NAME]...
                               [--with-checks] [--no-upload]
    python -m arize_kit redact --config cfg.yaml file.txt|file.json
    python -m arize_kit validate --config cfg.yaml
"""


import argparse
import json
import logging
import sys
from pathlib import Path

from .config import load_config


def _print_summary(summary: dict) -> None:
    print(f"records={summary['records']} pass_rate={summary['pass_rate']:.3f}")
    if "mean_strict_score" in summary:
        print(f"reference records={summary['records_with_reference']} perfect={summary['perfect_records']} "
              f"mean_strict={summary['mean_strict_score']:.3f} mean_lenient={summary['mean_lenient_score']:.3f}")
        for name, m in summary["fields"].items():
            extra = f" micro_f1={m['micro_f1']:.3f}" if "micro_f1" in m else ""
            print(f"  field {name:<14} strict_acc={m['strict_accuracy']:.2f} lenient={m['mean_lenient']:.3f}{extra}")
    for name, m in summary.get("checks", {}).items():
        print(f"  check {name:<22} pass_rate={m['pass_rate']:.2f} mean={m['mean_score']:.3f}")
    for name, m in summary.get("judges", {}).items():
        rate = "n/a" if m["pass_rate"] is None else f"{m['pass_rate']:.2f}"
        mean = "n/a" if m["mean_score"] is None else f"{m['mean_score']:.3f}"
        print(f"  judge {name:<22} judged={m['judged']} errors={m['errors']} pass_rate={rate} "
              f"mean={mean} labels={m['labels']}")


def main(argv: list[str] | None = None) -> int:
    try:
        from dotenv import load_dotenv
        load_dotenv()
    except ImportError:
        pass
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    ap = argparse.ArgumentParser(prog="arize_kit")
    sub = ap.add_subparsers(dest="cmd", required=True)

    run = sub.add_parser("run", help="batch-run a task over a dataset and evaluate")
    run.add_argument("--config", required=True)
    run.add_argument("--task", required=True, help="module:callable taking one input and returning output")
    run.add_argument("--dataset", help="JSONL with id/input/reference")
    run.add_argument("--inputs", help="directory of inputs")
    run.add_argument("--references", help="directory of <id>.json references")
    run.add_argument("--pattern", default="*.txt")
    run.add_argument("--report-dir", default="reports")
    run.add_argument("--offline", action="store_true")
    run.add_argument("--min-strict-score", type=float)
    run.add_argument("--judges", action="store_true", help="also run offline LLM judges")
    run.add_argument("--judge", action="append", help="limit to these judge names")

    jd = sub.add_parser("judge", help="run offline LLM judges over existing traces")
    jd.add_argument("--config", required=True)
    jd.add_argument("--traces", required=True, help="spans.jsonl, Arize export (.csv/.parquet/.jsonl)")
    jd.add_argument("--references", help="JSONL {span_id, reference} for reference-based judges")
    jd.add_argument("--span-name", help="only judge spans with this name (default: root spans)")
    jd.add_argument("--all-spans", action="store_true", help="include non-root spans")
    jd.add_argument("--judge", action="append", help="limit to these judge names")
    jd.add_argument("--with-checks", action="store_true", help="also run reference-free checks/golden fields")
    jd.add_argument("--no-upload", action="store_true", help="do not upload verdicts to Arize")
    jd.add_argument("--limit", type=int, help="judge at most N traces")
    jd.add_argument("--report-dir", default="reports/judges")

    red = sub.add_parser("redact", help="print a redacted version of a file")
    red.add_argument("--config")
    red.add_argument("path")

    val = sub.add_parser("validate", help="validate a config file")
    val.add_argument("--config", required=True)

    args = ap.parse_args(argv)

    if args.cmd == "validate":
        from .monitor import Monitor  # noqa: F401  (import check)
        from .evals import Evaluator
        from .pii import PiiRedactor
        cfg = load_config(args.config, arize={"enabled": False})
        PiiRedactor(cfg.pii)
        Evaluator(cfg.evaluation)
        print(f"OK: project={cfg.project_name} use_case={cfg.use_case} fields={list(cfg.evaluation.fields)} "
              f"checks={[c.get('name') or c['type'] for c in cfg.evaluation.checks]} "
              f"judges={[j.name for j in cfg.evaluation.judges]}")
        return 0

    if args.cmd == "judge":
        from .monitor import Monitor
        from .offline import attach_references, evaluate_traces, load_trace_records

        sys.path.insert(0, str(Path.cwd()))
        cfg = load_config(args.config, arize={"offline_path": str(Path(args.report_dir) / "judge_spans.jsonl")})
        if not cfg.evaluation.judges:
            print("no judges configured under evaluation.judges", file=sys.stderr)
            return 2
        records = load_trace_records(args.traces, span_name=args.span_name,
                                     root_only=not (args.all_spans or args.span_name))
        if args.references:
            attach_references(records, args.references)
        if args.limit:
            records = records[: args.limit]
        monitor = Monitor(cfg)
        _, summary = evaluate_traces(monitor, records, args.judge, include_checks=args.with_checks,
                                     upload=not args.no_upload, report_dir=args.report_dir)
        monitor.shutdown()
        _print_summary(summary)
        return 0

    if args.cmd == "redact":
        from .pii import PiiRedactor
        cfg = load_config(args.config)
        r = PiiRedactor(cfg.pii)
        text = Path(args.path).read_text(encoding="utf-8")
        if args.path.endswith(".json"):
            data = json.loads(text)
            print(json.dumps(r.redact(data, r.known_values(data)), indent=2, ensure_ascii=False))
        else:
            print(r.redact_text(text, r.known_values(text) if cfg.pii.first_line_name_heuristic else ()))
        return 0

    from .monitor import Monitor
    from .runner import import_callable, load_directory, load_jsonl, run_dataset

    overrides = {"arize": {"enabled": False}} if args.offline else {}
    cfg = load_config(args.config, **overrides)
    if not cfg.arize.online:
        Path(cfg.arize.offline_path).unlink(missing_ok=True)
    monitor = Monitor(cfg)
    sys.path.insert(0, str(Path.cwd()))
    task = import_callable(args.task)
    if args.dataset:
        records = load_jsonl(args.dataset)
    elif args.inputs:
        records = load_directory(args.inputs, args.references, args.pattern)
    else:
        ap.error("one of --dataset or --inputs is required")
    _, summary = run_dataset(monitor, task, records, report_dir=args.report_dir,
                             judges=args.judges, judge_names=args.judge)
    monitor.shutdown()
    _print_summary(summary)

    threshold = args.min_strict_score if args.min_strict_score is not None else cfg.evaluation.min_strict_score
    if threshold is not None and summary.get("mean_strict_score", 1.0) < threshold:
        print(f"FAILED: mean strict score {summary['mean_strict_score']:.3f} < {threshold}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
