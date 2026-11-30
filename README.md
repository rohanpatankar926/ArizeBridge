# ArizeBridge

Use-case-agnostic **PII-safe tracing and evaluation** for any LLM application:
chat, RAG, classification, extraction, ranking, agents, or a pipeline you have not named yet.
Nothing in the runtime is bound to a domain. A YAML file names the project, the output fields,
the checks, and the judges. Shipped configs such as resume parsing are examples only;
`configs/generic.yaml` is the starting point.

- **Tracing** – OpenTelemetry / OpenInference spans exported to **Arize AX**, and optionally to **SQL** or **Snowflake**.
- **PII redaction** – every span, evaluation explanation and judge prompt is redacted *before* it leaves the process.
- **Evaluations**
  - *Golden vs actual* accuracy (strict + lenient scores per field, entity matching, ranking metrics).
  - *Reference-free checks* for production data without labels (required, grounded, regex, ...).
  - *LLM-as-a-judge* (faithfulness, completeness, correctness, relevance, custom prompts) – online or offline.
- **Config-driven** – one YAML per use case; drop into any repository.

---

## Contents

1. [Install](#install)
2. [Quick start](#quick-start)
3. [Configuration](#configuration)
4. [PII redaction](#pii-redaction)
5. [Evaluations](#evaluations)
6. [LLM-as-a-judge](#llm-as-a-judge)
7. [Trace sinks: SQL / Snowflake](#trace-sinks-sql--snowflake)
8. [CLI](#cli)
9. [Integrating into another repository (Python guide)](#integrating-into-another-repository-python-guide)
10. [API reference](#api-reference)
11. [Environment variables](#environment-variables)
12. [Testing](#testing)
13. [Troubleshooting](#troubleshooting)

---

## Install

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -e ".[arize,dev]"
```

| Extra       | Adds                                            |
|-------------|-------------------------------------------------|
| `arize`     | Arize SDK + pandas (evaluation upload)          |
| `sql`       | SQLAlchemy (add a driver, e.g. `pyodbc`)        |
| `snowflake` | snowflake-connector-python, cryptography        |
| `presidio`  | Presidio NER for names / locations              |
| `openai`    | OpenAI client + OpenInference auto-instrumentor |
| `langchain` | LangChain auto-instrumentor                     |
| `dev`       | pytest, python-dotenv                           |

---

## Quick start

```powershell
copy .env.example .env      # fill ARIZE_SPACE_ID, ARIZE_API_KEY, PII_HASH_SALT
python -m arize_kit validate --config configs/generic.yaml
python -m arize_kit run --config configs/generic.yaml `
  --task examples.generic.task:answer `
  --inputs examples/generic/data/inputs `
  --references examples/generic/data/golden
```

Without Arize credentials (or with `--offline`) redacted spans go to `reports/spans.jsonl`
and results to `reports/eval_summary.json` / `reports/evaluations.csv`.

---

## Configuration

YAML / JSON / dict, with:

- `${VAR}` and `${VAR:-default}` expansion from the environment
- `extends: base.yaml` to inherit and override
- strict validation (unknown keys fail with the exact path)
- type coercion of env strings (bool / int / float)

```yaml
extends: base.yaml
project_name: ${ARIZE_PROJECT_NAME:-resume-parsing}
use_case: resume_parsing
environment: ${APP_ENV:-dev}
metadata: {team: talent-ai}

arize:
  enabled: true
  space_id: ${ARIZE_SPACE_ID}
  api_key: ${ARIZE_API_KEY}
  endpoint: https://otlp.arize.com/v1
  offline_path: reports/spans.jsonl
  log_evaluations: true
  batch_export: true
  set_global_tracer_provider: true
  instrumentors: [openai]            # openai | langchain | bedrock | <module path>

sink:
  type: ${TRACE_SINK:-none}          # none | sql | snowflake

pii:
  enabled: true
  salt: ${PII_HASH_SALT}
  strategy: hash                     # hash | mask | remove
  detectors: [email, profile_url, iban, card, dob, national_id, phone, address, postcode, ip]
  custom_patterns: [{name: EMPLOYEE_ID, pattern: "EMP\\d{6}"}]
  pii_fields: [name, email, phone, date_of_birth, address]
  known_value_fields: [name, email, phone, location]
  split_known_fields: [name, location]
  allowlist: ["TU Berlin"]
  first_line_name_heuristic: true
  presidio: {enabled: false, entities: [PERSON, LOCATION], threshold: 0.6}

evaluation:
  pass_threshold: 0.9
  min_strict_score: 0.9
  fuzzy_threshold: 0.88
  entity_match_threshold: 0.6
  source_field: null                 # key of a dict input that holds the source text
  fields:
    name:   {type: text}
    email:  {type: email}
    skills: {type: set, weight: 2, aliases: {js: javascript}}
    experience:
      type: list
      weight: 3
      keys: {title: text, company: text, start_date: date, end_date: date}
  checks:
    - {type: required, fields: [name, email]}
    - {type: grounded, fields: ["skills[]", "experience[].company"]}
  judges:
    - {name: faithfulness, template: faithfulness}
```

Shipped configs: `configs/base.yaml`, `resume_parsing.yaml`, `extraction.yaml`, `automatch.yaml`,
`candidate_enrichment.yaml`.

---

## PII redaction

Redaction runs inside the span exporter (`PiiRedactingSpanExporter`), so **nothing un-redacted is
exported** – to Arize, the local file, SQL or Snowflake.

| Layer | What it catches |
|-------|-----------------|
| Regex detectors | email, profile URLs, IBAN, cards (Luhn), DOB, national IDs, phone, address, postcode, IP |
| Custom patterns | your own regexes |
| Known values    | values of `known_value_fields` (from golden data, outputs, `known_pii=`) removed from every span of the trace |
| PII fields      | JSON keys listed in `pii_fields` are tokenised wherever they appear |
| First-line name | optional resume heuristic (top-level text only) |
| Presidio        | optional NER |
| Allowlist       | never redacted |

Strategies: `hash` → `<EMAIL_38e7d2>` (HMAC-SHA256 with `PII_HASH_SALT`, stable across spans and
phone formats), `mask` → `<EMAIL>`, `remove` → `""`.

```powershell
python -m arize_kit redact --config configs/resume_parsing.yaml examples/resume_parsing/data/resumes/cand_001.txt
```

---

## Evaluations

### Golden vs actual (comparators)

| Type | Behaviour |
|------|-----------|
| `text` | normalised / fuzzy match; company suffixes ignored |
| `exact` | exact match |
| `email`, `phone`, `date`, `number` | canonical forms (`tolerance` for numbers) |
| `set` | precision / recall / F1, `aliases` |
| `list` | entity matching on `keys`, per-key scoring |
| `ranking` | P@k, R@k, MRR, NDCG (`k`) |

Each field gives a **strict** and **lenient** score; the record gets `strict_score`, `lenient_score`,
`perfect`, `passed`. PII field values never appear in explanations.

### Reference-free checks

| Check | Purpose | Example |
|-------|---------|---------|
| `required` | present & non-empty | `{type: required, fields: [name, email]}` |
| `grounded` | value appears in source | `{type: grounded, fields: ["skills[]"]}` |
| `regex` | format | `{type: regex, field: email, pattern: "^.+@.+$"}` |
| `enum` | allowed values | `{type: enum, field: seniority, values: [junior, mid, senior]}` |
| `range` | numeric bounds | `{type: range, field: years_experience, min: 0, max: 60}` |
| `count` | list length | `{type: count, field: skills, min: 1, max: 100}` |
| `date_order` | start ≤ end | `{type: date_order, field: experience}` |
| `source_coverage` | every pattern match in source is covered | see `configs/resume_parsing.yaml` |
| `python` | custom function | `{type: python, function: mypkg.checks:fn}` |

### Online vs offline

| | Online (inside a request) | Offline (batch / later) |
|---|---|---|
| Checks | ✅ | ✅ |
| Golden comparison | when a reference is passed | ✅ |
| LLM judges | `run_on: online` / `both` | `run_on: offline` (default) / `both` |

Results are set on the span (`eval.*`) and uploaded to Arize as `eval.<name>.score|label|explanation`
against the span id (and to the SQL / Snowflake sink when enabled).

---

## LLM-as-a-judge

```yaml
evaluation:
  judge_client:
    provider: azure_openai              # openai | azure_openai | openai_compatible | callable
    base_url: ${JUDGE_BASE_URL}
    api_key: ${JUDGE_API_KEY}
    api_version: 2024-06-01
    model: ${JUDGE_MODEL:-gpt-4o-mini}
    timeout: 60
    max_retries: 3
  judge_max_workers: 4
  judges:
    - {name: faithfulness, template: faithfulness}
    - {name: completeness, template: completeness, run_on: both, sample_rate: 0.1}
    - {name: correctness,  template: reference_correctness}
    - name: skills_quality
      template: |
        Source: {source}
        Extracted skills: {output}
        Are the skills real, specific and supported by the source? {criteria}
        Answer with one of: {labels}
      labels: [good, bad]
      pass_labels: [good]
      fields: [skills]
```

| Template | Labels | Needs |
|----------|--------|-------|
| `faithfulness` | faithful / unfaithful | source |
| `completeness` | complete / partially_complete / incomplete | source |
| `reference_correctness` | correct / partially_correct / incorrect | reference |
| `match_relevance` | relevant / partially_relevant / irrelevant | source |
| `schema_quality` | good / acceptable / poor | – |

Judge options: `template`, `template_file`, `criteria`, `labels`, `pass_labels`, `fields`,
`requires_source`, `requires_reference`, `max_source_chars`, `max_output_chars`, `redact_inputs`,
`sample_rate`, `run_on`, `pass_threshold`, `weight`, `client`.

- Inputs are redacted before the call; explanations are redacted again.
- Retries on 429 / 5xx, JSON mode, robust verdict parsing.
- Errors / unparseable answers are reported but **never fail the record**.

---

## Trace sinks: SQL / Snowflake

```yaml
sink:
  type: ${TRACE_SINK:-none}          # none | sql | snowflake
  table_prefix: arize_kit_
  create_tables: true
  log_spans: true
  log_evaluations: true
  sql:
    url: ${TRACE_SQL_URL:-}
    schema: ${TRACE_SQL_SCHEMA:-}
    engine_options: {}
  snowflake:
    account: ${SNOWFLAKE_ACCOUNT:-}
    user: ${SNOWFLAKE_USER:-}
    password: ${SNOWFLAKE_PASSWORD:-}
    private_key_path: ${SNOWFLAKE_PRIVATE_KEY_PATH:-}
    private_key_passphrase: ${SNOWFLAKE_PRIVATE_KEY_PASSPHRASE:-}
    authenticator: ${SNOWFLAKE_AUTHENTICATOR:-}
    role: ${SNOWFLAKE_ROLE:-}
    warehouse: ${SNOWFLAKE_WAREHOUSE:-}
    database: ${SNOWFLAKE_DATABASE:-}
    schema: ${SNOWFLAKE_SCHEMA:-}
```

| Arize credentials | `sink.type` | Spans go to |
|---|---|---|
| set | none | Arize |
| set | sql / snowflake | Arize **and** the sink |
| not set | sql / snowflake | sink only |
| not set | none | `reports/spans.jsonl` |

SQL URLs: `mssql+pyodbc://user:pwd@server.database.windows.net/db?driver=ODBC+Driver+18+for+SQL+Server`,
`postgresql+psycopg://user:pwd@host/db`, `sqlite:///reports/traces.db`.

Tables:

- `arize_kit_spans`: `trace_id, span_id, parent_span_id, name, span_kind, status_code, status_message,
  start_time, end_time, duration_ms, project_name, use_case, environment, input_value, output_value,
  attributes, events, resource`
- `arize_kit_evaluations`: `span_id, project_name, use_case, environment, eval_name, score, label,
  explanation, created_at`

```sql
SELECT s.name, s.start_time, e.score
FROM arize_kit_spans s JOIN arize_kit_evaluations e ON e.span_id = s.span_id
WHERE s.parent_span_id IS NULL AND e.eval_name = 'overall_strict'
ORDER BY s.start_time DESC;

-- Snowflake JSON
SELECT name, PARSE_JSON(attributes):"llm.token_count.total"::INT AS tokens FROM ARIZE_KIT_SPANS;
```

Sink failures are logged, never raised into the application.

---

## CLI

```text
python -m arize_kit validate --config cfg.yaml
python -m arize_kit redact   --config cfg.yaml file.txt|file.json
python -m arize_kit run      --config cfg.yaml --task pkg.mod:fn (--dataset data.jsonl | --inputs dir [--references dir] [--pattern *.txt])
                             [--report-dir reports] [--offline] [--min-strict-score 0.9] [--judges] [--judge NAME]...
python -m arize_kit judge    --config cfg.yaml --traces FILE [--references labels.jsonl] [--span-name NAME]
                             [--all-spans] [--judge NAME]... [--with-checks] [--no-upload] [--limit N]
                             [--report-dir reports/judges]
```

Dataset JSONL line: `{"id": "...", "input": ..., "reference": {...}, "source": "...", "metadata": {...}}`.

---

## Integrating into another repository (Python guide)

A complete, copy-paste walkthrough. Example target: any service repo (`my_service/`).

### Step 1 – Add the dependency

```text
# requirements.txt
arize-kit[arize] @ file:///path/to/arize_kit      # or copy the arize_kit/ folder into the repo
sqlalchemy>=2.0; pyodbc                            # only if you use the SQL sink
snowflake-connector-python>=3.6                    # only if you use the Snowflake sink
```

### Step 2 – Add a config for your use case

```yaml
# observability/extraction.yaml
project_name: ${ARIZE_PROJECT_NAME:-job-extraction}
use_case: extraction
environment: ${APP_ENV:-dev}
arize:
  space_id: ${ARIZE_SPACE_ID}
  api_key: ${ARIZE_API_KEY}
sink:
  type: ${TRACE_SINK:-none}
  sql: {url: "${TRACE_SQL_URL:-}"}
pii:
  salt: ${PII_HASH_SALT}
evaluation:
  source_field: description
  fields:
    title: {type: text}
    skills: {type: set}
  checks:
    - {type: required, fields: [title]}
    - {type: grounded, fields: ["skills[]"]}
  judge_client:
    provider: openai_compatible
    base_url: ${JUDGE_BASE_URL}
    api_key: ${JUDGE_API_KEY}
    model: ${JUDGE_MODEL:-gpt-4o-mini}
  judges:
    - {name: faithfulness, template: faithfulness}
```

### Step 3 – Create one Monitor per process (safe adapter)

Observability must never break the business flow; wrap it once.

```python
# my_service/observability.py


import logging
import os
from contextlib import contextmanager
from typing import Any, Iterator

log = logging.getLogger(__name__)
_monitor = None


def get_monitor():
    """Lazy singleton; returns None when disabled or misconfigured."""
    global _monitor
    if _monitor is None and os.getenv("ARIZE_TRACING_ENABLED", "true").lower() == "true":
        try:
            from arize_kit import Monitor
            _monitor = Monitor.from_config(os.getenv("ARIZE_KIT_CONFIG", "observability/extraction.yaml"))
        except Exception:
            log.exception("arize_kit disabled: failed to initialise")
    return _monitor


@contextmanager
def span(name: str, kind: str = "CHAIN", **kwargs: Any) -> Iterator[Any]:
    m = get_monitor()
    if m is None:
        yield None
        return
    with m.span(name, kind, **kwargs) as s:
        yield s


def flush() -> None:
    m = get_monitor()
    if m is not None:
        try:
            m.flush()
        except Exception:
            log.exception("arize_kit flush failed")
```

### Step 4 – Trace a job (root span + child spans)

```python
# my_service/handler.py
from my_service import observability as obs


def handle_job(job_id: str, payload: dict) -> dict:
    try:
        with obs.span("extraction_job", "CHAIN", input=payload,
                      attributes={"job.id": job_id, "job.source": payload.get("source")}) as root:
            with obs.span("download", "TOOL", input={"blob": payload["blob_path"]}) as s:
                text = download(payload["blob_path"])
                if s: s.set_output({"chars": len(text)})

            with obs.span("llm.extract", "LLM", input=text,
                          attributes={"llm.model_name": "gpt-4o", "llm.provider": "azure"}) as s:
                result, usage = call_llm(text)
                if s:
                    s.set_output(result)
                    s.set_attribute("llm.token_count.prompt", usage["prompt_tokens"])
                    s.set_attribute("llm.token_count.completion", usage["completion_tokens"])

            if root:
                root.set_output(result)
                root.set_metadata({"pipeline_version": "2.3.0"})
                root.evaluate(result, source=text)   # checks + online judges
        return result
    finally:
        obs.flush()        # in serverless functions flush at the end of each invocation
```

Span kinds: `CHAIN, LLM, TOOL, RETRIEVER, EMBEDDING, AGENT, RERANKER, GUARDRAIL, EVALUATOR`.
Exceptions inside a span are recorded with a **redacted** message and status `ERROR`, then re-raised.

### Step 5 – Use the decorator instead of context managers

```python
from arize_kit import Monitor

monitor = Monitor.from_config("observability/extraction.yaml")


@monitor.trace(kind="TOOL")                       # sync
def normalise(text: str) -> str:
    return text.strip()


@monitor.trace(name="llm.extract", kind="LLM")    # async works the same
async def extract(text: str) -> dict:
    return await llm_client.extract(text)


@monitor.trace(kind="CHAIN", evaluate=True, source_arg="text")   # evaluate output against `text`
def pipeline(text: str) -> dict:
    return {"title": "Data Engineer", "skills": ["python"]}


@monitor.trace(capture_input=False)               # don't record arguments at all
def handle_secret(document: bytes) -> dict: ...
```

### Step 6 – Register extra PII for a trace

```python
with monitor.span("enrich_candidate", input=profile,
                  known_pii=[candidate["full_name"], candidate]) as s:   # literals or dicts
    s.add_known_pii(candidate["email"], "Jane Q. Doe")                    # add more later
    print(s.known_pii)                                                      # values removed from this trace
```

Known values are removed from **every** span of that trace, including ones already started.

### Step 7 – Redact data directly (logs, DB rows, prompts)

```python
from arize_kit import PiiRedactor, load_config

redactor = PiiRedactor(load_config("observability/extraction.yaml").pii)
# or reuse: redactor = monitor.redactor

text = "Jane Doe, jane@x.com, +49 151 2345678"
known = redactor.known_values({"name": "Jane Doe"})
print(redactor.redact_text(text, known))          # '<PII_..>, <EMAIL_..>, <PHONE_..>'
print(redactor.redact({"name": "Jane", "notes": text}, known))
print(redactor.is_pii_field("email"))             # True
log.info("payload=%s", redactor.redact(payload))
```

### Step 8 – Golden vs actual evaluation in code

```python
golden = {"title": "Data Engineer", "skills": ["Python", "SQL"]}
output = {"title": "data engineer", "skills": ["python", "Spark"]}

with monitor.span("extraction_eval", input=text, known_pii=[golden]) as s:
    s.set_output(output)
    r = s.evaluate(output, reference=golden, source=text, record_id="job-42")

print(r.strict_score, r.lenient_score, r.perfect, r.passed)
for name, f in r.fields.items():
    print(name, f.strict, f.lenient, f.label, f.explanation)
for name, c in r.checks.items():
    print(name, c.passed, c.score, c.explanation)
```

Evaluate without a span (e.g. in a worker that only has the span id):

```python
r = monitor.evaluate(output, reference=golden, source=text, span_id=saved_span_id)
monitor.flush()
```

Pure evaluation, no tracing at all:

```python
from arize_kit import Evaluator, load_config

cfg = load_config("observability/extraction.yaml", arize={"enabled": False})
evaluator = Evaluator(cfg.evaluation)
r = evaluator.evaluate(output, reference=golden, source=text)
print(r.to_dict())
```

### Step 9 – Production (no golden data): checks + online judges

```python
with monitor.span("extraction_job", input=text) as s:
    out = extract(text)
    s.set_output(out)
    r = s.evaluate(out, source=text)          # runs checks + judges with run_on: online|both
    if not r.passed:
        alert(f"low quality extraction: {r.check_score=}, {r.judge_score=}")
```

Control judges per call:

```python
s.evaluate(out, source=text, judges=None)        # no judges
s.evaluate(out, source=text, judges="offline")   # force offline judges now
s.evaluate(out, source=text, log_to_arize=False) # annotate span only, don't upload
```

### Step 10 – LLM-as-a-judge from code

```python
r = monitor.evaluator.evaluate(out, source=text, judges="offline",
                               known_values=monitor.redactor.known_values(out))
for name, j in r.judges.items():
    print(name, j.label, j.score, j.passed, j.explanation, j.latency_ms, j.usage, j.error)
print(r.judge_score)
```

Reuse an existing LLM client (APIM, OAuth, ...) as the judge:

```python
# my_service/judge_client.py
def complete(messages, model=None, temperature=0, max_tokens=800):
    resp = my_apim_client.chat(messages=messages, deployment=model,
                               temperature=temperature, max_tokens=max_tokens)
    return resp.text, {"prompt_tokens": resp.usage.input, "completion_tokens": resp.usage.output}
```

```yaml
evaluation:
  judge_client: {provider: callable, function: my_service.judge_client:complete, model: gpt-4o}
```

Use a judge standalone:

```python
from arize_kit.config import JudgeClientConfig, JudgeSpec
from arize_kit.evals import LLMJudge, BUILTIN_TEMPLATES, parse_verdict

judge = LLMJudge(JudgeSpec(name="faithfulness"),
                 JudgeClientConfig(provider="openai", model="gpt-4o-mini", api_key="sk-..."))
res = judge.judge(output=redacted_output, source=redacted_text)
print(res.label, res.score)
print(list(BUILTIN_TEMPLATES))
print(parse_verdict('{"label": "faithful", "score": 0.9}', ("faithful", "unfaithful")))
```

### Step 11 – Batch / CI evaluation on a golden dataset

```python
from arize_kit import Monitor, load_jsonl, load_directory, run_dataset
from my_service.extract import extract

monitor = Monitor.from_config("observability/extraction.yaml")
records = load_jsonl("observability/golden/dataset.jsonl")
# or: records = load_directory("data/inputs", "data/golden", pattern="*.txt")

results, summary = run_dataset(monitor, extract, records,
                               span_name="extraction_eval", report_dir="reports",
                               judges=True, judge_names=["faithfulness"])
monitor.shutdown()

print(summary["pass_rate"], summary.get("mean_strict_score"))
print(summary["fields"]["skills"])            # strict_accuracy, mean_lenient, micro_f1
print(summary.get("judges", {}))              # judged, errors, pass_rate, mean_score, labels, tokens
assert summary.get("mean_strict_score", 1) >= 0.9, "accuracy regression"
```

Build records yourself:

```python
from arize_kit import Record
records = [Record(id="job-1", input=text, reference=golden, source=text, metadata={"lang": "de"})]
```

### Step 12 – Offline judging of traces already in production

```python
from arize_kit import Monitor, load_trace_records, attach_references, evaluate_traces

monitor = Monitor.from_config("observability/extraction.yaml")
records = load_trace_records("arize_export.parquet")          # or reports/spans.jsonl / .csv / .jsonl
# records = load_trace_records("spans.jsonl", span_name="llm.extract")   # pick a specific span
attach_references(records, "labels.jsonl")                    # optional {span_id, reference}

results, summary = evaluate_traces(monitor, records[:500],
                                   judge_names=["faithfulness"],
                                   include_checks=True,       # also checks / golden fields
                                   upload=True,               # attach to original span ids in Arize
                                   report_dir="reports/judges")
monitor.shutdown()
```

### Step 13 – SQL / Snowflake trace logging

Switch via env (`TRACE_SINK=sql|snowflake`) or in code:

```python
monitor = Monitor.from_config("observability/extraction.yaml",
                              sink={"type": "sql",
                                    "sql": {"url": "mssql+pyodbc://user:pwd@srv/db?driver=ODBC+Driver+18+for+SQL+Server"}})

monitor = Monitor.from_config("observability/extraction.yaml",
                              sink={"type": "snowflake",
                                    "snowflake": {"account": "xy12345", "user": "SVC", "password": "...",
                                                  "warehouse": "WH", "database": "OBS", "schema": "TRACES"}})

print(monitor.sink)        # SqlSink / SnowflakeSink / None
```

Custom sink (e.g. Postgres via your own client, BigQuery, Kafka):

```python
from arize_kit.sinks import SINKS, TraceSink

class KafkaSink(TraceSink):
    def __init__(self, cfg):
        self.producer = make_producer()
    def write_spans(self, rows):          # list[dict] with SPAN_COLUMNS, already redacted
        for r in rows: self.producer.send("traces", r)
    def write_evaluations(self, rows):    # list[dict] with EVAL_COLUMNS
        for r in rows: self.producer.send("evals", r)
    def close(self):
        self.producer.flush()

SINKS["kafka"] = KafkaSink                 # then sink.type: kafka
```

### Step 14 – Custom checks and comparators

```python
from arize_kit import register_check, register_comparator
from arize_kit.evals import CheckResult, FieldResult, get_path


@register_check("has_summary")
def has_summary(cfg, output, source, reference, is_pii) -> CheckResult:
    ok = bool(get_path(output, cfg.get("field", "summary")))
    return CheckResult(cfg.get("name", "has_summary"), ok, float(ok), "present" if ok else "missing")


@register_comparator("skill_taxonomy")
def skill_taxonomy(name, spec, reference, output, ctx) -> FieldResult:
    ref, out = set(map(str.lower, reference or [])), set(map(str.lower, output or []))
    score = len(ref & out) / len(ref | out) if ref | out else 1.0
    return FieldResult(field=name, strict=float(ref == out), lenient=score,
                       label="match" if ref == out else "partial", explanation=f"jaccard={score:.2f}")
```

```yaml
evaluation:
  fields:
    skills: {type: skill_taxonomy}
  checks:
    - {type: has_summary, field: summary}
```

Import the module that registers them before creating the `Monitor`.

### Step 15 – Auto-instrument LLM SDKs

```yaml
arize:
  instrumentors: [openai, langchain]
```

Every OpenAI / LangChain call becomes an LLM span automatically – still redacted on export.

### Step 16 – Thread pools, async and Azure Functions

```python
import contextvars
from concurrent.futures import ThreadPoolExecutor

with monitor.span("batch") as root:
    with ThreadPoolExecutor(4) as pool:
        futures = [pool.submit(contextvars.copy_context().run, process, doc) for doc in docs]
```

```python
# Azure Function (Service Bus trigger)
def main(msg: func.ServiceBusMessage) -> None:
    body = json.loads(msg.get_body())
    try:
        with obs.span("resume_parsing_job", input=body, attributes={"message.id": msg.message_id}) as root:
            out = parse(body)
            if root:
                root.set_output(out)
                root.evaluate(out, source=body.get("text"))
    finally:
        obs.flush()
```

### Step 17 – Tests in the target repo

```python
# tests/test_observability.py
from opentelemetry.sdk.trace.export import SpanExporter, SpanExportResult
from arize_kit import Monitor, load_config


class MemoryExporter(SpanExporter):
    def __init__(self): self.spans = []
    def export(self, spans): self.spans.extend(spans); return SpanExportResult.SUCCESS


def test_no_pii_in_spans():
    cfg = load_config("observability/extraction.yaml",
                      arize={"enabled": False, "batch_export": False, "set_global_tracer_provider": False},
                      pii={"salt": "test"})
    exp = MemoryExporter()
    m = Monitor(cfg, exporter=exp)
    with m.span("job", input="Jane Doe jane@x.com") as s:
        s.set_output({"email": "jane@x.com"})
    m.flush()
    dump = "".join(sp.to_json() for sp in exp.spans)
    assert "jane@x.com" not in dump
```

### Step 18 – Checklist

1. Dependency added, `observability/<use_case>.yaml` created.
2. One `Monitor` per process via a safe adapter (`ARIZE_TRACING_ENABLED` kill switch).
3. Root span per job, child spans for LLM / tool calls, `evaluate()` on the final output.
4. `flush()` at the end of every job / function invocation.
5. Env vars set in every environment (especially `PII_HASH_SALT`).
6. Golden dataset + `run_dataset` / `arize_kit run` in CI with `min_strict_score`.
7. Optional: offline judges on a schedule, SQL / Snowflake sink for warehouse reporting.

The Renaissance resume-parsing Function App (`FnApp_resumeparsing/src/services/observability.py`) is a
reference integration.

---

## API reference

| Object | Signature / purpose |
|--------|---------------------|
| `load_config(source=None, **overrides)` | YAML path / dict / `FrameworkConfig` → validated `FrameworkConfig` |
| `Monitor(config, exporter=None, tracer_provider=None)` | tracing + redaction + evaluation + sinks |
| `Monitor.from_config(source, **overrides)` | load config and build a monitor |
| `monitor.span(name, kind="CHAIN", input=None, known_pii=None, attributes=None)` | context manager → `MonitoredSpan` |
| `monitor.trace(name=None, kind="CHAIN", capture_input=True, capture_output=True, evaluate=False, source_arg=None)` | decorator (sync / async) |
| `monitor.evaluate(output, reference=None, source=None, record_id=None, span_id=None, judges=None)` | evaluate, queue for upload if `span_id` |
| `monitor.annotate(span, result)` | write `eval.*` attributes onto a span |
| `monitor.queue_evaluation(span_id, result)` | queue a result for Arize / sink |
| `monitor.pending_evaluation_rows()` | preview queued rows |
| `monitor.flush()` | flush spans, upload evaluations, write sink; returns rows |
| `monitor.shutdown()` | flush + close (also runs at exit) |
| `monitor.redactor`, `monitor.evaluator`, `monitor.sink`, `monitor.config` | components |
| `MonitoredSpan.set_input / set_output / set_attribute / set_metadata` | redacted span data (chainable) |
| `MonitoredSpan.add_known_pii(*values)`, `.known_pii` | per-trace PII registry |
| `MonitoredSpan.evaluate(output, reference=None, source=None, record_id=None, log_to_arize=True, judges="online")` | evaluate + annotate + queue |
| `MonitoredSpan.span_id`, `.trace_id`, `.span` | ids / raw OTel span |
| `PiiRedactor(config)` | `.redact(obj, known)`, `.redact_text(text, known)`, `.known_values(*records)`, `.is_pii_field(name)` |
| `TracePiiRegistry(ttl_seconds=3600)` | per-trace known values |
| `Evaluator(config, is_pii=..., redactor=None)` | `.evaluate(output, reference, source, record_id, judges, known_values)`, `.apply_judges(...)`, `.resolve_source(...)` |
| `EvalResult` | `strict_score, lenient_score, perfect, passed, has_reference, fields, checks, check_score, judges, judge_score` |
| `FieldResult`, `CheckResult`, `JudgeResult` | per-field / per-check / per-judge results |
| `aggregate(results)` | summary dict (fields, checks, judges, pass rates) |
| `Record(id, input, reference=None, source=None, metadata=None)` | dataset item |
| `load_jsonl(path)`, `load_directory(inputs, references=None, pattern="*.txt")` | dataset loaders |
| `run_dataset(monitor, task, records, span_name=None, kind="CHAIN", task_kind="TOOL", report_dir=None, judges=False, judge_names=None)` | batch run + evaluate → `(results, summary)` |
| `TraceRecord`, `load_trace_records(path, span_name=None, root_only=True)` | load existing traces |
| `attach_references(records, path)` | add references by span id |
| `evaluate_traces(monitor, records, judge_names=None, include_checks=False, upload=True, report_dir=None)` | offline judges over traces |
| `LLMJudge(spec, default_client)`, `JudgeRunner`, `BUILTIN_TEMPLATES`, `parse_verdict` | judge building blocks |
| `register_check(name)`, `register_comparator(name)` | extension decorators |
| `arize_kit.sinks.TraceSink`, `SqlSink`, `SnowflakeSink`, `SINKS`, `build_sink` | trace sinks |

---

## Environment variables

| Variable | Purpose |
|----------|---------|
| `ARIZE_SPACE_ID`, `ARIZE_API_KEY` | Arize credentials (unset → no Arize export) |
| `ARIZE_OTLP_ENDPOINT` | default `https://otlp.arize.com/v1` |
| `ARIZE_PROJECT_NAME` | Arize project |
| `PII_HASH_SALT` | secret salt for PII tokens – **set in every environment** |
| `APP_ENV` | environment tag |
| `JUDGE_BASE_URL`, `JUDGE_API_KEY`, `JUDGE_MODEL` | LLM judge endpoint |
| `TRACE_SINK` | `none` / `sql` / `snowflake` |
| `TRACE_SQL_URL`, `TRACE_SQL_SCHEMA`, `TRACE_SINK_TABLE_PREFIX` | SQL sink |
| `SNOWFLAKE_ACCOUNT`, `SNOWFLAKE_USER`, `SNOWFLAKE_PASSWORD` | Snowflake |
| `SNOWFLAKE_PRIVATE_KEY_PATH`, `SNOWFLAKE_PRIVATE_KEY_PASSPHRASE`, `SNOWFLAKE_AUTHENTICATOR` | Snowflake alt. auth |
| `SNOWFLAKE_ROLE`, `SNOWFLAKE_WAREHOUSE`, `SNOWFLAKE_DATABASE`, `SNOWFLAKE_SCHEMA` | Snowflake location |
| `ARIZE_TRACING_ENABLED`, `ARIZE_KIT_CONFIG` | used by the adapter pattern in the integration guide |

---

## Testing

```powershell
python -m pytest tests -q
```

| File | Covers |
|------|--------|
| `tests/test_pii_framework.py` | span redaction, known values, strategies |
| `tests/test_evals_framework.py` | comparators, checks, configs, dataset run |
| `tests/test_judges.py` | judges (fake client), redacted prompts, offline trace judging |
| `tests/test_sinks.py` | SQL sink (SQLite), sink switch, evaluation rows |

---

## Troubleshooting

| Symptom | Fix |
|---------|-----|
| No traces in Arize | check `ARIZE_SPACE_ID` / `ARIZE_API_KEY`; without them spans go to `reports/spans.jsonl` |
| Evaluations missing in Arize | call `monitor.flush()`; spans must be exported before evaluations |
| Child spans not linked in threads | submit work with `contextvars.copy_context().run` |
| `unknown config keys at ...` | typo in YAML; the path shows where |
| Too much redacted (e.g. company names) | add to `pii.allowlist`; disable `first_line_name_heuristic` |
| Judge errors | check `judge_client` URL / key; errors are in `summary["judges"][name]["errors"]` |
| SQL sink `ImportError` | `pip install -e ".[sql]"` plus a driver (`pyodbc`, `psycopg`) |
| Snowflake auth fails | verify account locator / role; use key-pair via `SNOWFLAKE_PRIVATE_KEY_PATH` |
