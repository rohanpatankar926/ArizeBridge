"""SQL / Snowflake storage for (already redacted) spans and evaluation results.

Tables (prefix configurable, default `arize_kit_`):

  <prefix>spans        one row per span
  <prefix>evaluations  one row per (span, evaluation name)  -- long format

JSON payloads (attributes, events, resource) are stored as text; in Snowflake
query them with PARSE_JSON(attributes):"output.value".
"""


import json
import logging
import threading
from datetime import datetime, timezone
from typing import Any, Sequence

from opentelemetry.sdk.trace import ReadableSpan
from opentelemetry.sdk.trace.export import SpanExporter, SpanExportResult

from .config import FrameworkConfig, SinkConfig

log = logging.getLogger(__name__)

SPAN_COLUMNS = ["trace_id", "span_id", "parent_span_id", "name", "span_kind", "status_code", "status_message",
                "start_time", "end_time", "duration_ms", "project_name", "use_case", "environment",
                "input_value", "output_value", "attributes", "events", "resource"]
EVAL_COLUMNS = ["span_id", "project_name", "use_case", "environment", "eval_name", "score", "label",
                "explanation", "created_at"]


def _ts(ns: int | None) -> datetime | None:
    return datetime.fromtimestamp(ns / 1e9, tz=timezone.utc).replace(tzinfo=None) if ns else None


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, default=str)


def span_row(span: ReadableSpan, cfg: FrameworkConfig) -> dict[str, Any]:
    ctx = span.get_span_context()
    attrs = dict(span.attributes or {})
    return {
        "trace_id": format(ctx.trace_id, "032x"),
        "span_id": format(ctx.span_id, "016x"),
        "parent_span_id": format(span.parent.span_id, "016x") if span.parent else None,
        "name": span.name,
        "span_kind": attrs.get("openinference.span.kind"),
        "status_code": span.status.status_code.name,
        "status_message": span.status.description,
        "start_time": _ts(span.start_time),
        "end_time": _ts(span.end_time),
        "duration_ms": (span.end_time - span.start_time) / 1e6 if span.end_time and span.start_time else None,
        "project_name": cfg.project_name,
        "use_case": cfg.use_case,
        "environment": cfg.environment,
        "input_value": attrs.get("input.value"),
        "output_value": attrs.get("output.value"),
        "attributes": _json(attrs),
        "events": _json([{"name": e.name, "timestamp": e.timestamp, "attributes": dict(e.attributes or {})}
                         for e in span.events]),
        "resource": _json(dict(span.resource.attributes)) if span.resource else None,
    }


def evaluation_long_rows(rows: list[dict], cfg: FrameworkConfig) -> list[dict[str, Any]]:
    """Arize wide rows (`eval.<name>.score|label|explanation`) -> one row per evaluation."""
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    out = []
    for row in rows:
        names = {k[5:-6] for k in row if k.startswith("eval.") and k.endswith(".score")}
        for name in sorted(names):
            out.append({"span_id": row["context.span_id"], "project_name": cfg.project_name,
                        "use_case": cfg.use_case, "environment": cfg.environment, "eval_name": name,
                        "score": row.get(f"eval.{name}.score"), "label": row.get(f"eval.{name}.label"),
                        "explanation": row.get(f"eval.{name}.explanation"), "created_at": now})
    return out


class TraceSink:
    def write_spans(self, rows: list[dict[str, Any]]) -> None:
        raise NotImplementedError

    def write_evaluations(self, rows: list[dict[str, Any]]) -> None:
        raise NotImplementedError

    def close(self) -> None:
        pass


class SqlSink(TraceSink):
    """SQLAlchemy Core; works with SQL Server / Azure SQL, Postgres, MySQL, SQLite, ..."""

    def __init__(self, cfg: SinkConfig):
        try:
            import sqlalchemy as sa
        except ImportError as exc:
            raise ImportError("sql sink needs `pip install arize-kit[sql]` (sqlalchemy + driver)") from exc
        if not cfg.sql.url:
            raise ValueError("sink.sql.url is required for sink.type=sql")
        self._sa = sa
        self.engine = sa.create_engine(cfg.sql.url, pool_pre_ping=True, **cfg.sql.engine_options)
        md = sa.MetaData(schema=cfg.sql.schema or None)
        text, s = sa.Text, sa.String
        self.spans = sa.Table(
            f"{cfg.table_prefix}spans", md,
            sa.Column("trace_id", s(32), index=True), sa.Column("span_id", s(16), primary_key=True),
            sa.Column("parent_span_id", s(16)), sa.Column("name", s(255)), sa.Column("span_kind", s(32)),
            sa.Column("status_code", s(16)), sa.Column("status_message", text),
            sa.Column("start_time", sa.DateTime, index=True), sa.Column("end_time", sa.DateTime),
            sa.Column("duration_ms", sa.Float), sa.Column("project_name", s(255), index=True),
            sa.Column("use_case", s(128)), sa.Column("environment", s(64)),
            sa.Column("input_value", text), sa.Column("output_value", text),
            sa.Column("attributes", text), sa.Column("events", text), sa.Column("resource", text),
        )
        self.evals = sa.Table(
            f"{cfg.table_prefix}evaluations", md,
            sa.Column("id", sa.Integer, primary_key=True, autoincrement=True),
            sa.Column("span_id", s(16), index=True), sa.Column("project_name", s(255)),
            sa.Column("use_case", s(128)), sa.Column("environment", s(64)),
            sa.Column("eval_name", s(255), index=True), sa.Column("score", sa.Float),
            sa.Column("label", s(255)), sa.Column("explanation", text), sa.Column("created_at", sa.DateTime),
        )
        if cfg.create_tables:
            md.create_all(self.engine, checkfirst=True)

    def write_spans(self, rows: list[dict[str, Any]]) -> None:
        if rows:
            with self.engine.begin() as conn:
                conn.execute(self.spans.insert(), rows)

    def write_evaluations(self, rows: list[dict[str, Any]]) -> None:
        if rows:
            with self.engine.begin() as conn:
                conn.execute(self.evals.insert(), rows)

    def close(self) -> None:
        self.engine.dispose()


class SnowflakeSink(TraceSink):
    def __init__(self, cfg: SinkConfig):
        try:
            import snowflake.connector
        except ImportError as exc:
            raise ImportError("snowflake sink needs `pip install arize-kit[snowflake]`") from exc
        sf = cfg.snowflake
        if not (sf.account and sf.user):
            raise ValueError("sink.snowflake.account and sink.snowflake.user are required")
        params: dict[str, Any] = {k: v for k, v in {
            "account": sf.account, "user": sf.user, "password": sf.password, "role": sf.role,
            "warehouse": sf.warehouse, "database": sf.database, "schema": sf.schema,
            "authenticator": sf.authenticator, "token": sf.token,
        }.items() if v}
        if sf.private_key_path:
            params["private_key"] = _load_private_key(sf.private_key_path, sf.private_key_passphrase)
        params.update(sf.options)
        self._connect = lambda: snowflake.connector.connect(**params)
        self._conn = self._connect()
        self._lock = threading.Lock()
        self.spans_table = f"{cfg.table_prefix}spans".upper()
        self.evals_table = f"{cfg.table_prefix}evaluations".upper()
        if cfg.create_tables:
            self._execute(f"""CREATE TABLE IF NOT EXISTS {self.spans_table} (
                TRACE_ID VARCHAR(32), SPAN_ID VARCHAR(16), PARENT_SPAN_ID VARCHAR(16), NAME VARCHAR,
                SPAN_KIND VARCHAR(32), STATUS_CODE VARCHAR(16), STATUS_MESSAGE VARCHAR,
                START_TIME TIMESTAMP_NTZ, END_TIME TIMESTAMP_NTZ, DURATION_MS FLOAT, PROJECT_NAME VARCHAR,
                USE_CASE VARCHAR, ENVIRONMENT VARCHAR, INPUT_VALUE VARCHAR, OUTPUT_VALUE VARCHAR,
                ATTRIBUTES VARCHAR, EVENTS VARCHAR, RESOURCE VARCHAR)""")
            self._execute(f"""CREATE TABLE IF NOT EXISTS {self.evals_table} (
                SPAN_ID VARCHAR(16), PROJECT_NAME VARCHAR, USE_CASE VARCHAR, ENVIRONMENT VARCHAR,
                EVAL_NAME VARCHAR, SCORE FLOAT, LABEL VARCHAR, EXPLANATION VARCHAR, CREATED_AT TIMESTAMP_NTZ)""")

    def _execute(self, sql: str, seq: list[tuple] | None = None) -> None:
        with self._lock:
            for attempt in (1, 2):
                try:
                    cur = self._conn.cursor()
                    try:
                        cur.executemany(sql, seq) if seq is not None else cur.execute(sql)
                    finally:
                        cur.close()
                    return
                except Exception:
                    if attempt == 2 or not self._conn.is_closed():
                        raise
                    self._conn = self._connect()

    def _insert(self, table: str, columns: list[str], rows: list[dict[str, Any]]) -> None:
        if rows:
            cols = ", ".join(c.upper() for c in columns)
            marks = ", ".join(["%s"] * len(columns))
            self._execute(f"INSERT INTO {table} ({cols}) VALUES ({marks})",
                          [tuple(r.get(c) for c in columns) for r in rows])

    def write_spans(self, rows: list[dict[str, Any]]) -> None:
        self._insert(self.spans_table, SPAN_COLUMNS, rows)

    def write_evaluations(self, rows: list[dict[str, Any]]) -> None:
        self._insert(self.evals_table, EVAL_COLUMNS, rows)

    def close(self) -> None:
        try:
            self._conn.close()
        except Exception:
            pass


def _load_private_key(path: str, passphrase: str | None) -> bytes:
    from cryptography.hazmat.primitives import serialization
    with open(path, "rb") as f:
        key = serialization.load_pem_private_key(f.read(), password=passphrase.encode() if passphrase else None)
    return key.private_bytes(serialization.Encoding.DER, serialization.PrivateFormat.PKCS8,
                             serialization.NoEncryption())


SINKS = {"sql": SqlSink, "snowflake": SnowflakeSink}


def build_sink(cfg: SinkConfig) -> TraceSink | None:
    if not cfg.enabled:
        return None
    if cfg.type not in SINKS:
        raise ValueError(f"sink.type must be one of none|{'|'.join(SINKS)}, got {cfg.type!r}")
    return SINKS[cfg.type](cfg)


class SinkSpanExporter(SpanExporter):
    """Writes spans to a TraceSink. Never raises into the application."""

    def __init__(self, sink: TraceSink, cfg: FrameworkConfig):
        self.sink = sink
        self.cfg = cfg

    def export(self, spans: Sequence[ReadableSpan]) -> SpanExportResult:
        try:
            self.sink.write_spans([span_row(s, self.cfg) for s in spans])
            return SpanExportResult.SUCCESS
        except Exception:
            log.exception("Failed to write %d spans to %s sink", len(spans), self.cfg.sink.type)
            return SpanExportResult.FAILURE

    def shutdown(self) -> None:
        self.sink.close()


class FanOutSpanExporter(SpanExporter):
    """Sends the same (redacted) batch to several exporters."""

    def __init__(self, exporters: list[SpanExporter]):
        self.exporters = exporters

    def export(self, spans: Sequence[ReadableSpan]) -> SpanExportResult:
        ok = True
        for e in self.exporters:
            try:
                ok = e.export(spans) == SpanExportResult.SUCCESS and ok
            except Exception:
                log.exception("Span exporter %s failed", type(e).__name__)
                ok = False
        return SpanExportResult.SUCCESS if ok else SpanExportResult.FAILURE

    def force_flush(self, timeout_millis: int = 30000) -> bool:
        return all(e.force_flush(timeout_millis) for e in self.exporters)

    def shutdown(self) -> None:
        for e in self.exporters:
            e.shutdown()
