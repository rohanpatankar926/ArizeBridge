"""LLM-as-a-judge evaluators.

Judges are configured under `evaluation.judges` and, by default, only ever see
PII-redacted inputs. They run offline (dataset runs, exported traces) unless a
judge sets `run_on: online|both`.
"""


import importlib
import json
import logging
import os
import random
import re
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable, Protocol

from ..config import JudgeClientConfig, JudgeSpec
from .normalize import get_path
from .results import JudgeResult

log = logging.getLogger(__name__)

SYSTEM_PROMPT = """You are a meticulous, impartial evaluator of AI system outputs
(extraction, generation, retrieval, classification, ranking, agents, or any other task).
Some values are redacted for privacy and appear as placeholders such as <EMAIL_3f9a1c>,
<PHONE_25bb63> or <PII_b7a433>. Treat a placeholder as a valid, present value; if the
same placeholder appears in both the source and the output, the values match. Never
attempt to guess or reproduce redacted values.
Respond ONLY with a JSON object: {"label": <one of the allowed labels>, "score": <number 0..1>,
"explanation": <short reason, max 3 sentences, no personal data>}."""


@dataclass(frozen=True)
class JudgeTemplate:
    prompt: str
    labels: tuple[str, ...]
    pass_labels: tuple[str, ...]
    requires_source: bool = False
    requires_reference: bool = False


_SOURCE = "SOURCE (document, query, context, or task input):\n<<<\n{source}\n>>>\n"
_OUTPUT = "MODEL OUTPUT (text or JSON):\n<<<\n{output}\n>>>\n"
_REFERENCE = "REFERENCE / EXPECTED OUTPUT:\n<<<\n{reference}\n>>>\n"
_TAIL = "\n{criteria}\nAllowed labels: {labels}.\nReturn the JSON verdict."

BUILTIN_TEMPLATES: dict[str, JudgeTemplate] = {
    "faithfulness": JudgeTemplate(
        "Task: decide whether every claim or value in the output is supported by the source. "
        "A value is unsupported if it is not stated in or directly derivable from the source "
        "(hallucinated, contradicted, or attributed to the wrong entity). Missing values do NOT "
        "make the output unfaithful.\n\n" + _SOURCE + "\n" + _OUTPUT + _TAIL,
        ("faithful", "unfaithful"), ("faithful",), requires_source=True),
    "completeness": JudgeTemplate(
        "Task: decide whether the output captures everything the source supports that the task "
        "asked for. Do not penalise information the source does not contain.\n\n"
        + _SOURCE + "\n" + _OUTPUT + _TAIL,
        ("complete", "partially_complete", "incomplete"), ("complete",), requires_source=True),
    "reference_correctness": JudgeTemplate(
        "Task: compare the output with the reference (ground truth). Judge semantic equivalence: "
        "formatting, ordering, abbreviations and synonyms are fine; wrong, missing or extra "
        "facts are not.\n\n" + _REFERENCE + "\n" + _OUTPUT + _TAIL,
        ("correct", "partially_correct", "incorrect"), ("correct",), requires_reference=True),
    "match_relevance": JudgeTemplate(
        "Task: given the source (query, request, or context), judge whether the output is relevant "
        "and, if it is a ranked list, sensibly ordered (most relevant first).\n\n"
        + _SOURCE + "\n" + _OUTPUT + _TAIL,
        ("relevant", "partially_relevant", "irrelevant"), ("relevant",), requires_source=True),
    "schema_quality": JudgeTemplate(
        "Task: judge whether the output is well-formed for downstream use: values are in the right "
        "fields when structured, numbers and dates are plausible, text is not truncated or "
        "duplicated, and lists contain discrete items.\n\n" + _OUTPUT + _TAIL,
        ("good", "acceptable", "poor"), ("good", "acceptable")),
}


class JudgeClient(Protocol):
    model: str | None

    def complete(self, messages: list[dict[str, str]]) -> tuple[str, dict[str, Any]]: ...


class HttpChatClient:
    """Minimal chat-completions client (stdlib only) for OpenAI, Azure OpenAI and
    OpenAI-compatible gateways such as APIM."""

    def __init__(self, cfg: JudgeClientConfig):
        self.cfg = cfg
        self.model = cfg.model
        provider = cfg.provider
        if provider == "openai":
            base = (cfg.base_url or "https://api.openai.com/v1").rstrip("/")
            self.url = base if base.endswith("/chat/completions") else f"{base}/chat/completions"
        elif provider == "azure_openai":
            if not (cfg.base_url and cfg.model):
                raise ValueError("azure_openai judge client needs base_url and model (deployment)")
            self.url = (f"{cfg.base_url.rstrip('/')}/openai/deployments/{cfg.model}/chat/completions"
                        f"?api-version={cfg.api_version or '2024-06-01'}")
        elif provider == "openai_compatible":
            if not cfg.base_url:
                raise ValueError("openai_compatible judge client needs base_url")
            base = cfg.base_url.rstrip("/")
            self.url = base if "/chat/completions" in base else f"{base}/chat/completions"
            if cfg.api_version and "api-version" not in self.url:
                self.url += ("&" if "?" in self.url else "?") + f"api-version={cfg.api_version}"
        else:
            raise ValueError(f"unknown judge provider {provider!r}")

        self.headers = {"Content-Type": "application/json", **cfg.headers}
        api_key = cfg.api_key or os.environ.get(
            "AZURE_OPENAI_API_KEY" if provider == "azure_openai" else "OPENAI_API_KEY", "")
        if api_key:
            header = cfg.api_key_header or ("api-key" if provider == "azure_openai" else "Authorization")
            self.headers[header] = f"Bearer {api_key}" if header == "Authorization" else api_key

    def complete(self, messages: list[dict[str, str]]) -> tuple[str, dict[str, Any]]:
        body: dict[str, Any] = {"messages": messages, "temperature": self.cfg.temperature,
                                "max_tokens": self.cfg.max_tokens}
        if self.cfg.model and self.cfg.provider != "azure_openai":
            body["model"] = self.cfg.model
        if self.cfg.json_mode:
            body["response_format"] = {"type": "json_object"}
        data = json.dumps(body).encode()

        delay = 1.0
        for attempt in range(self.cfg.max_retries + 1):
            req = urllib.request.Request(self.url, data=data, headers=self.headers, method="POST")
            try:
                with urllib.request.urlopen(req, timeout=self.cfg.timeout) as resp:
                    payload = json.loads(resp.read().decode("utf-8"))
                return payload["choices"][0]["message"]["content"] or "", payload.get("usage") or {}
            except urllib.error.HTTPError as exc:
                retryable = exc.code == 429 or exc.code >= 500
                if not retryable or attempt == self.cfg.max_retries:
                    raise RuntimeError(f"judge endpoint returned HTTP {exc.code}") from None
            except (urllib.error.URLError, TimeoutError) as exc:
                if attempt == self.cfg.max_retries:
                    raise RuntimeError(f"judge endpoint unreachable: {type(exc).__name__}") from None
            time.sleep(delay)
            delay *= 2
        raise RuntimeError("unreachable")


class CallableClient:
    """Delegates to a project function, e.g. an existing APIM client with OAuth."""

    def __init__(self, cfg: JudgeClientConfig):
        if not cfg.function:
            raise ValueError("callable judge client needs `function: pkg.module:fn`")
        module, _, attr = cfg.function.partition(":")
        obj: Any = importlib.import_module(module)
        for part in attr.split("."):
            obj = getattr(obj, part)
        self._fn: Callable[..., Any] = obj
        self.cfg = cfg
        self.model = cfg.model

    def complete(self, messages: list[dict[str, str]]) -> tuple[str, dict[str, Any]]:
        out = self._fn(messages=messages, model=self.cfg.model, temperature=self.cfg.temperature,
                       max_tokens=self.cfg.max_tokens)
        if isinstance(out, tuple):
            return str(out[0]), dict(out[1] or {})
        return str(out), {}


def build_client(cfg: JudgeClientConfig) -> JudgeClient:
    return CallableClient(cfg) if cfg.provider == "callable" else HttpChatClient(cfg)


def _truncate(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    head = int(limit * 0.7)
    return f"{text[:head]}\n[... truncated ...]\n{text[-(limit - head):]}"


def _to_text(value: Any) -> str:
    if value is None:
        return "(none)"
    if isinstance(value, str):
        return value
    return json.dumps(value, ensure_ascii=False, indent=1, default=str)


def parse_verdict(text: str, labels: tuple[str, ...]) -> tuple[str, float | None, str]:
    """Robustly extracts (label, score, explanation) from a judge response."""
    data: dict[str, Any] = {}
    try:
        data = json.loads(text)
    except (json.JSONDecodeError, TypeError):
        m = re.search(r"\{.*\}", text or "", re.DOTALL)
        if m:
            try:
                data = json.loads(m.group(0))
            except json.JSONDecodeError:
                data = {}
    raw_label = str(data.get("label", "")).strip().lower().replace(" ", "_")
    lowered = {l.lower(): l for l in labels}
    label = lowered.get(raw_label)
    if label is None:
        for l in sorted(labels, key=len, reverse=True):
            if re.search(rf"\b{re.escape(l.lower())}\b", (text or "").lower()):
                label = l
                break
    score: float | None = None
    try:
        score = max(0.0, min(1.0, float(data["score"])))
    except (KeyError, TypeError, ValueError):
        if label is not None and len(labels) > 1:
            score = 1.0 - labels.index(label) / (len(labels) - 1)
    explanation = str(data.get("explanation") or "").strip()
    return label or "unparseable", score, explanation


class LLMJudge:
    def __init__(self, spec: JudgeSpec, default_client: JudgeClientConfig):
        self.spec = spec
        self.client_cfg = spec.client or default_client
        self._client: JudgeClient | None = None

        builtin = BUILTIN_TEMPLATES.get(spec.template)
        if spec.template_file:
            prompt = Path(spec.template_file).read_text(encoding="utf-8")
        elif builtin:
            prompt = builtin.prompt
        else:
            prompt = spec.template
        self.prompt = prompt
        self.labels = tuple(spec.labels) or (builtin.labels if builtin else ("pass", "fail"))
        self.pass_labels = set(spec.pass_labels) or set(builtin.pass_labels if builtin else ("pass",))
        self.requires_source = spec.requires_source if spec.requires_source is not None else (
            builtin.requires_source if builtin else "{source}" in prompt)
        self.requires_reference = spec.requires_reference if spec.requires_reference is not None else (
            builtin.requires_reference if builtin else "{reference}" in prompt)
        if spec.run_on not in ("offline", "online", "both"):
            raise ValueError(f"judge {spec.name!r}: run_on must be offline|online|both")

    @property
    def client(self) -> JudgeClient:
        if self._client is None:
            self._client = build_client(self.client_cfg)
        return self._client

    def runs_in(self, mode: str) -> bool:
        return self.spec.run_on == "both" or self.spec.run_on == mode

    def applicable(self, source: str | None, reference: Any) -> bool:
        return not ((self.requires_source and not source) or (self.requires_reference and reference is None))

    def build_messages(self, output: Any, source: str | None, reference: Any) -> list[dict[str, str]]:
        if self.spec.fields:
            output = {f: get_path(output, f) for f in self.spec.fields}
            if isinstance(reference, dict):
                reference = {f: get_path(reference, f) for f in self.spec.fields}
        values = {
            "source": _truncate(source or "(none)", self.spec.max_source_chars),
            "output": _truncate(_to_text(output), self.spec.max_output_chars),
            "reference": _truncate(_to_text(reference), self.spec.max_output_chars),
            "criteria": self.spec.criteria or "",
            "labels": ", ".join(self.labels),
        }
        user = self.prompt.format_map(_SafeDict(values))
        return [{"role": "system", "content": SYSTEM_PROMPT}, {"role": "user", "content": user}]

    def judge(self, output: Any, source: str | None = None, reference: Any = None) -> JudgeResult:
        """Inputs must already be redacted (see JudgeRunner)."""
        t0 = time.perf_counter()
        try:
            text, usage = self.client.complete(self.build_messages(output, source, reference))
        except Exception as exc:
            return JudgeResult(self.spec.name, "error", None, False, f"judge error: {exc}",
                               self.client_cfg.model, (time.perf_counter() - t0) * 1000,
                               error=type(exc).__name__, weight=self.spec.weight)
        label, score, explanation = parse_verdict(text, self.labels)
        latency = (time.perf_counter() - t0) * 1000
        if label == "unparseable":
            return JudgeResult(self.spec.name, label, None, False, "judge response could not be parsed",
                               self.client_cfg.model, latency, usage, error="unparseable", weight=self.spec.weight)
        passed = label in self.pass_labels and (score is None or score >= self.spec.pass_threshold)
        return JudgeResult(self.spec.name, label, score, passed, explanation, self.client_cfg.model,
                           latency, usage, weight=self.spec.weight)


class _SafeDict(dict):
    def __missing__(self, key: str) -> str:
        return "{" + key + "}"


@dataclass
class JudgeTask:
    output: Any
    source: str | None = None
    reference: Any = None
    known_values: Iterable[str] = field(default_factory=tuple)


class JudgeRunner:
    """Redacts inputs and runs judges concurrently over many records."""

    def __init__(self, judges: list[LLMJudge], redactor: Any = None, max_workers: int = 4,
                 rng: random.Random | None = None):
        self.judges = judges
        self.redactor = redactor
        self.max_workers = max_workers
        self.rng = rng or random.Random()

    def _prepare(self, judge: LLMJudge, task: JudgeTask) -> tuple[Any, str | None, Any]:
        if not (judge.spec.redact_inputs and self.redactor is not None and self.redactor.enabled):
            return task.output, task.source, task.reference
        known = list(task.known_values)
        return (self.redactor.redact(task.output, known),
                self.redactor.redact_text(task.source, known) if task.source else task.source,
                self.redactor.redact(task.reference, known) if task.reference is not None else None)

    def _selected(self, mode: str, names: Iterable[str] | None) -> list[LLMJudge]:
        wanted = set(names) if names else None
        return [j for j in self.judges if j.runs_in(mode) and (wanted is None or j.spec.name in wanted)]

    def run(self, tasks: list[JudgeTask], mode: str = "offline",
            names: Iterable[str] | None = None) -> list[dict[str, JudgeResult]]:
        judges = self._selected(mode, names)
        results: list[dict[str, JudgeResult]] = [{} for _ in tasks]
        jobs = []
        for i, task in enumerate(tasks):
            for judge in judges:
                if judge.applicable(task.source, task.reference) and self.rng.random() < judge.spec.sample_rate:
                    jobs.append((i, judge))
        if not jobs:
            return results

        def work(item: tuple[int, LLMJudge]) -> tuple[int, JudgeResult]:
            i, judge = item
            out, src, ref = self._prepare(judge, tasks[i])
            res = judge.judge(out, src, ref)
            if self.redactor is not None:
                res.explanation = self.redactor.redact_text(res.explanation, tasks[i].known_values)
            return i, res

        with ThreadPoolExecutor(max_workers=max(1, self.max_workers)) as pool:
            for i, res in pool.map(work, jobs):
                results[i][res.name] = res
        return results
