"""arize_kit: use-case-agnostic PII-safe tracing and evaluation for LLM systems."""
from .config import FrameworkConfig, load_config
from .evals import (
    BUILTIN_TEMPLATES, CheckResult, EvalResult, Evaluator, FieldResult, JudgeResult, LLMJudge, aggregate,
    register_check, register_comparator,
)
from .monitor import MonitoredSpan, Monitor
from .offline import TraceRecord, attach_references, evaluate_traces, load_trace_records
from .pii import PiiRedactor, TracePiiRegistry
from .runner import Record, load_directory, load_jsonl, run_dataset

__all__ = [
    "BUILTIN_TEMPLATES", "CheckResult", "EvalResult", "Evaluator", "FieldResult", "FrameworkConfig",
    "JudgeResult", "LLMJudge", "Monitor", "MonitoredSpan", "PiiRedactor", "Record", "TracePiiRegistry",
    "TraceRecord", "aggregate", "attach_references", "evaluate_traces", "load_config", "load_directory",
    "load_jsonl", "load_trace_records", "register_check", "register_comparator", "run_dataset",
]
__version__ = "0.3.0"
