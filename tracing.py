

import importlib
import json
import logging
import threading
from pathlib import Path
from typing import TYPE_CHECKING, Sequence

from opentelemetry import trace
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import Event, ReadableSpan, TracerProvider
from opentelemetry.sdk.trace.export import (
    BatchSpanProcessor, SimpleSpanProcessor, SpanExporter, SpanExportResult,
)
from opentelemetry.trace import Status

from .config import FrameworkConfig
from .pii import PiiRedactor, TracePiiRegistry

if TYPE_CHECKING:
    from .sinks import TraceSink

log = logging.getLogger(__name__)

_INSTRUMENTORS = {
    "openai": ("openinference.instrumentation.openai", "OpenAIInstrumentor"),
    "langchain": ("openinference.instrumentation.langchain", "LangChainInstrumentor"),
    "llama_index": ("openinference.instrumentation.llama_index", "LlamaIndexInstrumentor"),
    "bedrock": ("openinference.instrumentation.bedrock", "BedrockInstrumentor"),
    "anthropic": ("openinference.instrumentation.anthropic", "AnthropicInstrumentor"),
    "vertexai": ("openinference.instrumentation.vertexai", "VertexAIInstrumentor"),
    "litellm": ("openinference.instrumentation.litellm", "LiteLLMInstrumentor"),
    "dspy": ("openinference.instrumentation.dspy", "DSPyInstrumentor"),
}


class PiiRedactingSpanExporter(SpanExporter):
    """Wraps any exporter and scrubs attributes, events and status messages of every
    span (including auto-instrumented LLM/framework spans) before export."""

    def __init__(self, inner: SpanExporter, redactor: PiiRedactor, registry: TracePiiRegistry):
        self._inner = inner
        self._redactor = redactor
        self._registry = registry

    def _value(self, value, known):
        if isinstance(value, str):
            return self._redactor.redact_text(value, known)
        if isinstance(value, (list, tuple)):
            return tuple(self._value(v, known) for v in value)
        return value

    def _attrs(self, attrs, known):
        return {k: self._value(v, known) for k, v in (attrs or {}).items()}

    def redact_span(self, span: ReadableSpan) -> ReadableSpan:
        known = self._registry.get(span.context.trace_id)
        status = span.status
        if status.description:
            status = Status(status.status_code, self._redactor.redact_text(status.description, known))
        return ReadableSpan(
            name=span.name, context=span.context, parent=span.parent, resource=span.resource,
            attributes=self._attrs(span.attributes, known),
            events=[Event(e.name, self._attrs(e.attributes, known), e.timestamp) for e in span.events],
            links=span.links, kind=span.kind, status=status,
            start_time=span.start_time, end_time=span.end_time,
            instrumentation_scope=span.instrumentation_scope,
        )

    def export(self, spans: Sequence[ReadableSpan]) -> SpanExportResult:
        redacted = [self.redact_span(s) for s in spans]
        for s in spans:
            if s.parent is None:
                self._registry.discard(s.context.trace_id)
        return self._inner.export(redacted)

    def shutdown(self) -> None:
        self._inner.shutdown()

    def force_flush(self, timeout_millis: int = 30000) -> bool:
        return self._inner.force_flush(timeout_millis)


class JsonlFileSpanExporter(SpanExporter):
    """Offline exporter for local runs/CI; lets you inspect exactly what would be sent."""

    def __init__(self, path: str | Path):
        self._path = Path(path)
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()

    def export(self, spans: Sequence[ReadableSpan]) -> SpanExportResult:
        with self._lock, self._path.open("a", encoding="utf-8") as f:
            for s in spans:
                f.write(json.dumps(json.loads(s.to_json()), ensure_ascii=False) + "\n")
        return SpanExportResult.SUCCESS

    def shutdown(self) -> None:
        pass


def build_tracer_provider(cfg: FrameworkConfig, redactor: PiiRedactor, registry: TracePiiRegistry,
                          exporter: SpanExporter | None = None, sink: "TraceSink | None" = None) -> TracerProvider:
    from .sinks import FanOutSpanExporter, SinkSpanExporter

    if exporter is None:
        if cfg.arize.online:
            from opentelemetry.exporter.otlp.proto.grpc.trace_exporter import OTLPSpanExporter
            exporter = OTLPSpanExporter(endpoint=cfg.arize.endpoint,
                                        headers={"space_id": cfg.arize.space_id, "api_key": cfg.arize.api_key})
        elif sink is None or not cfg.sink.log_spans:
            if cfg.arize.enabled:
                log.warning("Arize credentials not set; exporting redacted spans to %s", cfg.arize.offline_path)
            exporter = JsonlFileSpanExporter(cfg.arize.offline_path)
    exporters = [e for e in (exporter,) if e is not None]
    if sink is not None and cfg.sink.log_spans:
        exporters.append(SinkSpanExporter(sink, cfg))
    exporter = exporters[0] if len(exporters) == 1 else FanOutSpanExporter(exporters)

    provider = TracerProvider(resource=Resource.create({
        "model_id": cfg.project_name,
        "openinference.project.name": cfg.project_name,
        "service.name": cfg.project_name,
        "deployment.environment": cfg.environment,
        "app.use_case": cfg.use_case,
    }))
    wrapped = PiiRedactingSpanExporter(exporter, redactor, registry)
    provider.add_span_processor(BatchSpanProcessor(wrapped) if cfg.arize.batch_export else SimpleSpanProcessor(wrapped))

    if cfg.arize.set_global_tracer_provider:
        trace.set_tracer_provider(provider)

    for name in cfg.arize.instrumentors:
        module_name, cls_name = _INSTRUMENTORS.get(name, (name, None))
        try:
            module = importlib.import_module(module_name)
            cls = getattr(module, cls_name) if cls_name else next(
                getattr(module, a) for a in dir(module) if a.endswith("Instrumentor") and a != "BaseInstrumentor")
            cls().instrument(tracer_provider=provider)
        except (ImportError, StopIteration, AttributeError) as exc:
            log.warning("Could not enable instrumentor %r: %s", name, exc)
    return provider
