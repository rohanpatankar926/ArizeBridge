"""Typed, validated configuration. Load from YAML/JSON/dict; `${VAR}` and
`${VAR:-default}` are expanded from the environment."""


import dataclasses
import json
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, get_type_hints

DEFAULT_PII_FIELDS = [
    "name", "full_name", "first_name", "last_name", "email", "phone", "mobile", "location",
    "address", "date_of_birth", "dob", "linkedin", "github", "website", "nationality",
    "national_id", "passport", "iban", "salary",
]
ALL_DETECTORS = [
    "email", "profile_url", "iban", "card", "dob", "national_id", "phone", "address", "postcode", "ip",
]


@dataclass
class ArizeConfig:
    enabled: bool = True
    space_id: str | None = None
    api_key: str | None = None
    endpoint: str = "https://otlp.arize.com/v1"
    offline_path: str = "reports/spans.jsonl"
    log_evaluations: bool = True
    set_global_tracer_provider: bool = True
    instrumentors: list[str] = field(default_factory=list)
    batch_export: bool = True

    @property
    def online(self) -> bool:
        return bool(self.enabled and self.space_id and self.api_key)


@dataclass
class PresidioConfig:
    enabled: bool = False
    entities: list[str] = field(default_factory=lambda: ["PERSON", "LOCATION"])
    threshold: float = 0.6
    language: str = "en"


@dataclass
class CustomPattern:
    name: str
    pattern: str
    flags: str = ""


@dataclass
class PiiConfig:
    enabled: bool = True
    salt: str = "change-me"
    strategy: str = "hash"  # hash | mask | remove
    detectors: list[str] = field(default_factory=lambda: list(ALL_DETECTORS))
    custom_patterns: list[CustomPattern] = field(default_factory=list)
    pii_fields: list[str] = field(default_factory=lambda: list(DEFAULT_PII_FIELDS))
    known_value_fields: list[str] = field(default_factory=lambda: ["name", "full_name", "email", "phone", "location"])
    split_known_fields: list[str] = field(default_factory=lambda: ["name", "full_name", "location"])
    allowlist: list[str] = field(default_factory=list)
    min_known_value_length: int = 3
    first_line_name_heuristic: bool = False
    presidio: PresidioConfig = field(default_factory=PresidioConfig)


@dataclass
class FieldSpec:
    type: str = "text"  # text|exact|email|phone|date|number|set|list|ranking|<custom>
    weight: float = 1.0
    aliases: dict[str, str] = field(default_factory=dict)
    keys: dict[str, str] = field(default_factory=dict)
    tolerance: float = 0.0
    k: int = 10
    pii: bool | None = None
    options: dict[str, Any] = field(default_factory=dict)


@dataclass
class JudgeClientConfig:
    """LLM endpoint used by judges.

    provider: openai | azure_openai | openai_compatible | callable
      - openai:            base_url defaults to https://api.openai.com/v1
      - azure_openai:      base_url = https://<resource>.openai.azure.com, model = deployment name
      - openai_compatible: base_url = any chat-completions endpoint (APIM, vLLM, Foundry, ...)
      - callable:          function = "pkg.module:fn" (messages, model, **params) -> str | (str, usage)
    """
    provider: str = "openai"
    model: str | None = None
    base_url: str | None = None
    api_key: str | None = None
    api_key_header: str | None = None
    api_version: str | None = None
    headers: dict[str, str] = field(default_factory=dict)
    function: str | None = None
    timeout: float = 60.0
    max_retries: int = 3
    temperature: float = 0.0
    max_tokens: int = 800
    json_mode: bool = True


@dataclass
class JudgeSpec:
    """One LLM-as-a-judge evaluator. `template` is a built-in name or a literal prompt
    using {source} {output} {reference} {criteria} {labels} placeholders."""
    name: str
    template: str = "faithfulness"
    template_file: str | None = None
    criteria: str | None = None
    labels: list[str] = field(default_factory=list)
    pass_labels: list[str] = field(default_factory=list)
    fields: list[str] = field(default_factory=list)
    requires_reference: bool | None = None
    requires_source: bool | None = None
    max_source_chars: int = 12000
    max_output_chars: int = 12000
    redact_inputs: bool = True
    sample_rate: float = 1.0
    run_on: str = "offline"  # offline | online | both
    pass_threshold: float = 0.5
    weight: float = 1.0
    client: JudgeClientConfig | None = None


@dataclass
class EvaluationConfig:
    fields: dict[str, FieldSpec] = field(default_factory=dict)
    checks: list[dict[str, Any]] = field(default_factory=list)
    judges: list[JudgeSpec] = field(default_factory=list)
    judge_client: JudgeClientConfig = field(default_factory=JudgeClientConfig)
    judge_max_workers: int = 4
    fuzzy_threshold: float = 0.88
    entity_match_threshold: float = 0.6
    pass_threshold: float = 0.9
    min_strict_score: float | None = None
    source_field: str | None = None
    # Words ignored during fuzzy text comparison. Empty by default so scores stay
    # use-case neutral; a resume/company config can set ["ltd", "inc", "gmbh", ...].
    company_suffixes: list[str] = field(default_factory=list)


@dataclass
class SqlSinkConfig:
    """Any SQLAlchemy URL: mssql+pyodbc://..., postgresql+psycopg://..., sqlite:///traces.db"""
    url: str | None = None
    schema: str | None = None
    engine_options: dict[str, Any] = field(default_factory=dict)


@dataclass
class SnowflakeSinkConfig:
    """Auth: password, key-pair (private_key_path [+ private_key_passphrase]),
    or authenticator (externalbrowser | oauth with token)."""
    account: str | None = None
    user: str | None = None
    password: str | None = None
    private_key_path: str | None = None
    private_key_passphrase: str | None = None
    authenticator: str | None = None
    token: str | None = None
    role: str | None = None
    warehouse: str | None = None
    database: str | None = None
    schema: str | None = None
    options: dict[str, Any] = field(default_factory=dict)


@dataclass
class SinkConfig:
    """Secondary trace store. type: none | sql | snowflake (one at a time).
    Spans are PII-redacted before they reach the sink, exactly as for Arize."""
    type: str = "none"
    table_prefix: str = "arize_kit_"
    create_tables: bool = True
    log_spans: bool = True
    log_evaluations: bool = True
    sql: SqlSinkConfig = field(default_factory=SqlSinkConfig)
    snowflake: SnowflakeSinkConfig = field(default_factory=SnowflakeSinkConfig)

    @property
    def enabled(self) -> bool:
        return self.type not in ("", "none", None)


@dataclass
class FrameworkConfig:
    project_name: str = "default-project"
    use_case: str = "generic"
    environment: str = "dev"
    metadata: dict[str, Any] = field(default_factory=dict)
    arize: ArizeConfig = field(default_factory=ArizeConfig)
    sink: SinkConfig = field(default_factory=SinkConfig)
    pii: PiiConfig = field(default_factory=PiiConfig)
    evaluation: EvaluationConfig = field(default_factory=EvaluationConfig)


_ENV_RE = re.compile(r"\$\{(\w+)(?::-(.*?))?\}")


def _expand(value: Any) -> Any:
    if isinstance(value, str):
        def sub(m: re.Match) -> str:
            return os.getenv(m[1], m[2] if m[2] is not None else "")
        expanded = _ENV_RE.sub(sub, value)
        return expanded if expanded != "" or value == "" else None
    if isinstance(value, dict):
        return {k: _expand(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_expand(v) for v in value]
    return value


def _build(cls, data: Any, path: str = ""):
    if data is None:
        return cls()
    if not isinstance(data, dict):
        raise ValueError(f"config '{path or cls.__name__}' must be a mapping")
    hints = get_type_hints(cls)
    known = {f.name for f in dataclasses.fields(cls)}
    unknown = set(data) - known
    if unknown:
        raise ValueError(f"unknown config keys at '{path or 'root'}': {sorted(unknown)}")
    kwargs = {}
    for name, value in data.items():
        hint = hints[name]
        sub = f"{path}.{name}" if path else name
        dc = _dataclass_in(hint)
        if dc is not None:
            kwargs[name] = None if value is None and hint is not dc else _build(dc, value, sub)
        elif name == "judges" and cls is EvaluationConfig:
            kwargs[name] = [_build(JudgeSpec, v, f"{sub}[{i}]") for i, v in enumerate(value or [])]
        elif name == "fields" and cls is EvaluationConfig:
            kwargs[name] = {k: _build(FieldSpec, v if isinstance(v, dict) else {"type": v}, f"{sub}.{k}")
                            for k, v in (value or {}).items()}
        elif name == "custom_patterns":
            kwargs[name] = [_build(CustomPattern, v, f"{sub}[{i}]") for i, v in enumerate(value or [])]
        else:
            kwargs[name] = _coerce(hint, value, sub)
    return cls(**kwargs)


def _dataclass_in(hint: Any) -> Any:
    if dataclasses.is_dataclass(hint):
        return hint
    if getattr(hint, "__origin__", None) in (list, dict, tuple, set):
        return None
    for arg in getattr(hint, "__args__", ()):
        if dataclasses.is_dataclass(arg):
            return arg
    return None


def _coerce(hint: Any, value: Any, path: str) -> Any:
    """Env-expanded values arrive as strings; convert them to the declared scalar type."""
    if not isinstance(value, str):
        return value
    args = set(getattr(hint, "__args__", ())) or {hint}
    try:
        if bool in args:
            if value.lower() in ("true", "1", "yes", "on"):
                return True
            if value.lower() in ("false", "0", "no", "off"):
                return False
        if float in args:
            return float(value)
        if int in args:
            return int(value)
    except ValueError as exc:
        raise ValueError(f"config '{path}': cannot convert {value!r} to {hint}") from exc
    return value


def _deep_merge(base: dict, override: dict) -> dict:
    out = dict(base)
    for k, v in override.items():
        out[k] = _deep_merge(out[k], v) if isinstance(v, dict) and isinstance(out.get(k), dict) else v
    return out


def load_config(source: str | Path | dict | FrameworkConfig | None = None, **overrides: Any) -> FrameworkConfig:
    """`overrides` are deep-merged, e.g. load_config("x.yaml", arize={"enabled": False})."""
    if isinstance(source, FrameworkConfig):
        return source
    data: dict = {}
    if isinstance(source, dict):
        data = source
    elif source is not None:
        data = load_raw(Path(source))
    data = _deep_merge(data, overrides)
    cfg = _build(FrameworkConfig, _expand(data))

    cfg.arize.space_id = cfg.arize.space_id or os.getenv("ARIZE_SPACE_ID")
    cfg.arize.api_key = cfg.arize.api_key or os.getenv("ARIZE_API_KEY")
    if os.getenv("ARIZE_OTLP_ENDPOINT") and cfg.arize.endpoint == ArizeConfig.endpoint:
        cfg.arize.endpoint = os.environ["ARIZE_OTLP_ENDPOINT"]
    if cfg.pii.salt in (None, "", "change-me") and os.getenv("PII_HASH_SALT"):
        cfg.pii.salt = os.environ["PII_HASH_SALT"]
    if cfg.pii.strategy not in ("hash", "mask", "remove"):
        raise ValueError("pii.strategy must be one of hash|mask|remove")
    return cfg


def load_raw(path: Path) -> dict:
    text = path.read_text(encoding="utf-8")
    if path.suffix in (".yaml", ".yml"):
        import yaml
        data = yaml.safe_load(text) or {}
    else:
        data = json.loads(text)
    if "extends" in data:
        data = _deep_merge(load_raw(path.parent / data.pop("extends")), data)
    return data
