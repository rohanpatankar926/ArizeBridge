

import logging
import re
from typing import Iterable

from .config import ArizeConfig
from .evals.results import EvalResult
from .pii import PiiRedactor

log = logging.getLogger(__name__)


def evaluation_rows(items: Iterable[tuple[str, EvalResult]], redactor: PiiRedactor | None = None) -> list[dict]:
    """One row per span in Arize's `eval.<name>.{score,label,explanation}` format."""
    safe = redactor.redact_text if redactor else (lambda s: s)
    rows = []
    for span_id, r in items:
        row: dict = {"context.span_id": span_id}

        def put(name: str, score: float | None, label: str, explanation: str) -> None:
            if score is None:
                return
            name = re.sub(r"\W+", "_", name).strip("_")
            row[f"eval.{name}.score"] = float(score)
            row[f"eval.{name}.label"] = label
            row[f"eval.{name}.explanation"] = safe(explanation)

        if r.has_reference:
            put("overall_strict", r.strict_score, "perfect" if r.perfect else "imperfect",
                f"strict={r.strict_score:.3f} lenient={r.lenient_score:.3f}")
            put("overall_lenient", r.lenient_score, "pass" if r.passed else "fail", "weighted partial-credit score")
            for name, f in r.fields.items():
                put(f"{name}_accuracy", f.strict, f.label, f.explanation)
        for name, c in r.checks.items():
            put(f"check_{name}", c.score, "pass" if c.passed else "fail", c.explanation)
        if r.check_score is not None:
            put("checks_overall", r.check_score, "pass" if all(c.passed for c in r.checks.values()) else "fail",
                f"{sum(c.passed for c in r.checks.values())}/{len(r.checks)} checks passed")
        for name, j in r.judges.items():
            if j.error is None:
                put(f"judge_{name}", j.score if j.score is not None else float(j.passed), j.label, j.explanation)
        rows.append(row)
    return rows


def upload_evaluations(rows: list[dict], cfg: ArizeConfig, project_name: str) -> bool:
    if not rows:
        return True
    if not (cfg.online and cfg.log_evaluations):
        return False
    import pandas as pd
    from arize.pandas.logger import Client

    df = pd.DataFrame(rows)
    client = Client(space_id=cfg.space_id, api_key=cfg.api_key)
    response = client.log_evaluations_sync(dataframe=df, project_name=project_name)
    log.info("Logged %d evaluation rows to Arize project %r: %s", len(df), project_name, response)
    return True
