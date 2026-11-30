

import atexit
import functools
import inspect
import json
import logging
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Iterator

from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SpanExporter
from opentelemetry.trace import Span, Status, StatusCode

from .arize_logger import evaluation_rows, upload_evaluations
from .config import FrameworkConfig, load_config
from .evals import EvalResult, Evaluator
from .pii import PiiRedactor, TracePiiRegistry
from .sinks import build_sink, evaluation_long_rows
from .tracing import build_tracer_provider

log = logging.getLogger(__name__)
SPAN_KINDS = {"CHAIN", "LLM", "TOOL", "RETRIEVER", "EMBEDDING", "AGENT", "RERANKER", "EVALUATOR", "GUARDRAIL"}


def _to_text(value: Any) -> tuple[str, str]:
    if isinstance(value, str):
        return value, "text/plain"
    return json.dumps(value, ensure_ascii=False, default=str), "application/json"


class MonitoredSpan:
    """Thin wrapper around an OTel span that redacts everything written to it."""

    def __init__(self, monitor: "Monitor", span: Span):
        self._m = monitor
        self.span = span
        self.trace_id = span.get_span_context().trace_id

    @property
    def span_id(self) -> str:
        return format(self.span.get_span_context().span_id, "016x")

    @property
    def known_pii(self) -> set[str]:
        return self._m.registry.get(self.trace_id)

    def add_known_pii(self, *values: Any) -> "MonitoredSpan":
        """Register PII for this trace: short strings are taken literally (e.g. a candidate
        name); dicts/lists contribute their configured PII fields."""
        literal = {v for v in values if isinstance(v, str) and "\n" not in v and len(v) <= 120}
        self._m.registry.register(self.trace_id, literal | self._collect(*values))
        return self

    def _collect(self, *values: Any) -> set[str]:
        structured = [v for v in values if isinstance(v, (dict, list, tuple))]
        found = self._m.redactor.known_values(*structured)
        if self._m.config.pii.first_line_name_heuristic:
            found |= self._m.redactor.known_values(*[v for v in values if isinstance(v, str)])
        return found

    def _track(self, value: Any) -> None:
        found = self._collect(value)
        if found:
            self._m.registry.register(self.trace_id, found)

    def _safe(self, value: Any) -> Any:
        return self._m.redactor.redact(value, self.known_pii)

    def set_input(self, value: Any) -> "MonitoredSpan":
        self._track(value)
        text, mime = _to_text(self._safe(value))
        self.span.set_attribute("input.value", text)
        self.span.set_attribute("input.mime_type", mime)
        return self

    def set_output(self, value: Any) -> "MonitoredSpan":
        self._track(value)
        text, mime = _to_text(self._safe(value))
        self.span.set_attribute("output.value", text)
        self.span.set_attribute("output.mime_type", mime)
        return self

    def set_attribute(self, key: str, value: Any) -> "MonitoredSpan":
        if isinstance(value, (dict, list)):
            value = _to_text(self._safe(value))[0]
        elif isinstance(value, str):
            value = self._safe(value)
        self.span.set_attribute(key, value)
        return self

    def set_metadata(self, metadata: dict[str, Any]) -> "MonitoredSpan":
        self.span.set_attribute("metadata", _to_text(self._safe(metadata))[0])
        return self

    def evaluate(self, output: Any, reference: Any = None, source: str | None = None,
                 record_id: str | None = None, log_to_arize: bool = True,
                 judges: str | None = "online") -> EvalResult:
        """Runs configured evals, writes scores onto this span and queues them for Arize.
        Only judges with `run_on: online|both` run here (pass judges=None to skip)."""
        if reference is not None:
            self._track(reference)
        result = self._m.evaluator.evaluate(output, reference, source, record_id,
                                            judges=judges, known_values=self.known_pii)
        self._m.annotate(self.span, result)
        if log_to_arize:
            self._m.queue_evaluation(self.span_id, result)
        return result


class Monitor:
    """Entry point. One instance per service/use case:

        monitor = Monitor.from_config("observability/parsing.yaml")
        with monitor.span("parse_resume", input=text) as s:
            out = parse(text)
            s.set_output(out)
            s.evaluate(out, reference=golden, source=text)
    """

    def __init__(self, config: FrameworkConfig, exporter: SpanExporter | None = None,
                 tracer_provider: TracerProvider | None = None):
        self.config = config
        self.redactor = PiiRedactor(config.pii)
        self.registry = TracePiiRegistry()
        self.evaluator = Evaluator(config.evaluation, self.redactor.is_pii_field, self.redactor)
        self.sink = build_sink(config.sink)
        self.provider = tracer_provider or build_tracer_provider(config, self.redactor, self.registry, exporter,
                                                                 self.sink)
        self.tracer = self.provider.get_tracer("arize_kit", schema_url=None)
        self._pending: list[tuple[str, EvalResult]] = []
        self._lock = threading.Lock()
        self._closed = False
        atexit.register(self.shutdown)

    @classmethod
    def from_config(cls, source: str | Path | dict | FrameworkConfig | None = None, **overrides: Any) -> "Monitor":
        return cls(load_config(source, **overrides))

    @contextmanager
    def span(self, name: str, kind: str = "CHAIN", input: Any = None, known_pii: Any = None,
             attributes: dict[str, Any] | None = None) -> Iterator[MonitoredSpan]:
        kind = kind.upper()
        if kind not in SPAN_KINDS:
            raise ValueError(f"kind must be one of {sorted(SPAN_KINDS)}")
        with self.tracer.start_as_current_span(name, record_exception=False, set_status_on_exception=False) as raw:
            ms = MonitoredSpan(self, raw)
            raw.set_attribute("openinference.span.kind", kind)
            raw.set_attribute("app.use_case", self.config.use_case)
            if known_pii is not None:
                ms.add_known_pii(*(known_pii if isinstance(known_pii, (list, tuple, set)) else [known_pii]))
            if input is not None:
                ms.set_input(input)
            for k, v in (attributes or {}).items():
                ms.set_attribute(k, v)
            try:
                yield ms
            except Exception as exc:
                msg = self.redactor.redact_text(f"{type(exc).__name__}: {exc}", ms.known_pii)
                raw.set_status(Status(StatusCode.ERROR, msg))
                raw.add_event("exception", {"exception.type": type(exc).__name__, "exception.message": msg})
                raise

    def trace(self, name: str | None = None, kind: str = "CHAIN", capture_input: bool = True,
              capture_output: bool = True, evaluate: bool = False,
              source_arg: str | None = None) -> Callable:
        """Decorator for sync/async functions. With evaluate=True, reference-free checks run
        on the return value (`source_arg` names the argument holding the source text)."""
        def deco(fn: Callable) -> Callable:
            span_name = name or fn.__qualname__
            sig = inspect.signature(fn)

            def _prepare(args, kwargs):
                bound = sig.bind_partial(*args, **kwargs)
                params = {k: v for k, v in bound.arguments.items() if k not in ("self", "cls")}
                inp = next(iter(params.values())) if len(params) == 1 else params
                src = params.get(source_arg) if source_arg else (inp if isinstance(inp, str) else None)
                return inp, src

            def _finish(ms: MonitoredSpan, result: Any, src: Any) -> None:
                if capture_output:
                    ms.set_output(result)
                if evaluate:
                    ms.evaluate(result, source=src)

            if inspect.iscoroutinefunction(fn):
                @functools.wraps(fn)
                async def awrapper(*args, **kwargs):
                    inp, src = _prepare(args, kwargs)
                    with self.span(span_name, kind, input=inp if capture_input else None) as ms:
                        result = await fn(*args, **kwargs)
                        _finish(ms, result, src)
                        return result
                return awrapper

            @functools.wraps(fn)
            def wrapper(*args, **kwargs):
                inp, src = _prepare(args, kwargs)
                with self.span(span_name, kind, input=inp if capture_input else None) as ms:
                    result = fn(*args, **kwargs)
                    _finish(ms, result, src)
                    return result
            return wrapper
        return deco

    def evaluate(self, output: Any, reference: Any = None, source: str | None = None,
                 record_id: str | None = None, span_id: str | None = None,
                 judges: str | None = None) -> EvalResult:
        """Evaluate without opening a span. Pass `span_id` to attach the result to an
        existing trace in Arize (e.g. a golden label that arrived days later) and
        judges="offline" to include offline LLM judges."""
        known = self.redactor.known_values(output, reference) if self.redactor.enabled else set()
        result = self.evaluator.evaluate(output, reference, source, record_id, judges=judges, known_values=known)
        if span_id:
            self.queue_evaluation(span_id, result)
        return result

    def annotate(self, span: Span, result: EvalResult) -> None:
        if result.strict_score is not None:
            span.set_attribute("eval.strict_score", result.strict_score)
            span.set_attribute("eval.lenient_score", result.lenient_score)
            span.set_attribute("eval.perfect", bool(result.perfect))
        if result.check_score is not None:
            span.set_attribute("eval.check_score", result.check_score)
        span.set_attribute("eval.passed", result.passed)
        for name, f in result.fields.items():
            span.set_attribute(f"eval.field.{name}.score", f.strict)
            span.set_attribute(f"eval.field.{name}.label", f.label)
        for name, c in result.checks.items():
            span.set_attribute(f"eval.check.{name}.score", c.score)
            span.set_attribute(f"eval.check.{name}.passed", c.passed)
        if result.judge_score is not None:
            span.set_attribute("eval.judge_score", result.judge_score)
        for name, j in result.judges.items():
            span.set_attribute(f"eval.judge.{name}.label", j.label)
            span.set_attribute(f"eval.judge.{name}.passed", j.passed)
            if j.score is not None:
                span.set_attribute(f"eval.judge.{name}.score", j.score)

    def queue_evaluation(self, span_id: str, result: EvalResult) -> None:
        with self._lock:
            self._pending.append((span_id, result))

    def pending_evaluation_rows(self) -> list[dict]:
        with self._lock:
            return evaluation_rows(list(self._pending), self.redactor)

    def flush(self) -> list[dict]:
        """Flushes spans, then uploads queued evaluations (spans must exist in Arize first)."""
        self.provider.force_flush()
        with self._lock:
            pending, self._pending = self._pending, []
        rows = evaluation_rows(pending, self.redactor)
        try:
            upload_evaluations(rows, self.config.arize, self.config.project_name)
        except Exception:
            log.exception("Failed to upload evaluations to Arize")
        if self.sink is not None and self.config.sink.log_evaluations and rows:
            try:
                self.sink.write_evaluations(evaluation_long_rows(rows, self.config))
            except Exception:
                log.exception("Failed to write evaluations to %s sink", self.config.sink.type)
        return rows

    def shutdown(self) -> None:
        if self._closed:
            return
        self._closed = True
        self.flush()
        self.provider.shutdown()
