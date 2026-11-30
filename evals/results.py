

from dataclasses import asdict, dataclass, field
from typing import Any


@dataclass
class FieldResult:
    """Golden-vs-actual result for one field. `strict` is exact-after-normalisation,
    `lenient` gives partial credit."""
    field: str
    strict: float
    lenient: float
    label: str
    explanation: str
    weight: float = 1.0
    metrics: dict[str, float] = field(default_factory=dict)
    tp: int = 0
    n_reference: int = 0
    n_output: int = 0


@dataclass
class CheckResult:
    """Reference-free check (works on production data without golden labels)."""
    name: str
    passed: bool
    score: float
    explanation: str
    weight: float = 1.0


@dataclass
class JudgeResult:
    """LLM-as-a-judge verdict. `error` is set when the judge could not produce one;
    errored judges are excluded from pass/fail decisions."""
    name: str
    label: str
    score: float | None
    passed: bool
    explanation: str
    model: str | None = None
    latency_ms: float | None = None
    usage: dict[str, Any] = field(default_factory=dict)
    error: str | None = None
    weight: float = 1.0


@dataclass
class EvalResult:
    record_id: str | None = None
    fields: dict[str, FieldResult] = field(default_factory=dict)
    checks: dict[str, CheckResult] = field(default_factory=dict)
    judges: dict[str, JudgeResult] = field(default_factory=dict)
    judge_score: float | None = None
    strict_score: float | None = None
    lenient_score: float | None = None
    check_score: float | None = None
    perfect: bool | None = None
    passed: bool = True
    metadata: dict[str, Any] = field(default_factory=dict)

    @property
    def has_reference(self) -> bool:
        return bool(self.fields)

    def to_dict(self) -> dict:
        return asdict(self)
