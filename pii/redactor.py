

import hashlib
import hmac
import re
import threading
from typing import Any, Iterable

from ..config import PiiConfig
from .detectors import BUILTIN_DETECTORS, Detector, compile_custom

_NAME_LINE = re.compile(r"^[A-ZÀ-Ý][\w'À-ÿ-]+(?:\s+[A-ZÀ-Ý][\w'À-ÿ.-]+){1,3}$")


def canonical(kind: str, value: str) -> str:
    """Canonical form used for hashing so equal values get equal tokens across formats."""
    v = value.strip().lower()
    if kind == "PHONE":
        digits = re.sub(r"\D", "", v)
        return digits[-9:] if len(digits) >= 9 else digits
    if kind in ("IBAN", "CARD", "NATIONAL_ID"):
        return re.sub(r"[\s-]", "", v)
    return re.sub(r"\s+", " ", v)


class PiiRedactor:
    """Config-driven redactor for free text and structured records."""

    def __init__(self, config: PiiConfig | None = None):
        self.config = config or PiiConfig()
        self._salt = (self.config.salt or "").encode()
        self._pii_fields = {f.lower() for f in self.config.pii_fields}
        unknown = set(self.config.detectors) - set(BUILTIN_DETECTORS)
        if unknown:
            raise ValueError(f"unknown PII detectors: {sorted(unknown)}; available: {sorted(BUILTIN_DETECTORS)}")
        self._detectors: list[Detector] = [
            *(compile_custom(p.name, p.pattern, p.flags) for p in self.config.custom_patterns),
            *(BUILTIN_DETECTORS[name] for name in BUILTIN_DETECTORS if name in self.config.detectors),
        ]
        self._allow = sorted({a for a in self.config.allowlist if a}, key=len, reverse=True)
        self._presidio = None
        self._presidio_lock = threading.Lock()

    @property
    def enabled(self) -> bool:
        return self.config.enabled

    def is_pii_field(self, name: str) -> bool:
        return name.lower() in self._pii_fields

    def token(self, kind: str, value: str) -> str:
        kind = kind.upper()
        if self.config.strategy == "remove":
            return ""
        if self.config.strategy == "mask":
            return f"<{kind}>"
        digest = hmac.new(self._salt, canonical(kind, str(value)).encode(), hashlib.sha256).hexdigest()[:6]
        return f"<{kind}_{digest}>"

    def _presidio_engine(self):
        if self._presidio is None:
            with self._presidio_lock:
                if self._presidio is None:
                    from presidio_analyzer import AnalyzerEngine
                    self._presidio = AnalyzerEngine()
        return self._presidio

    def redact_text(self, text: str, known_values: Iterable[str] = ()) -> str:
        if not self.enabled or not text or not isinstance(text, str):
            return text

        protected: dict[str, str] = {}
        for i, phrase in enumerate(self._allow):
            placeholder = f"\x00ALLOW{i}\x00"
            if phrase in text:
                text = text.replace(phrase, placeholder)
                protected[placeholder] = phrase

        for det in self._detectors:
            def _sub(m: re.Match, det=det) -> str:
                full = m.group(0)
                if det.validator and not det.validator(full):
                    return full
                if "v" in m.groupdict() and m.group("v") is not None:
                    s, e = m.start("v") - m.start(), m.end("v") - m.start()
                    return full[:s] + self.token(det.kind, m.group("v")) + full[e:]
                return self.token(det.kind, full)
            text = det.pattern.sub(_sub, text)

        min_len = self.config.min_known_value_length
        values = {v.strip() for v in known_values if isinstance(v, str) and len(v.strip()) >= min_len}
        for value in sorted(values - set(self._allow), key=len, reverse=True):
            text = re.sub(rf"(?i)(?<!\w){re.escape(value)}(?!\w)", self.token("PII", value), text)

        if self.config.presidio.enabled:
            p = self.config.presidio
            results = self._presidio_engine().analyze(text=text, entities=p.entities, language=p.language)
            for r in sorted(results, key=lambda r: r.start, reverse=True):
                if r.score >= p.threshold and "\x00" not in text[r.start:r.end]:
                    text = text[: r.start] + self.token(r.entity_type, text[r.start:r.end]) + text[r.end:]

        for placeholder, phrase in protected.items():
            text = text.replace(placeholder, phrase)
        return text

    def redact(self, obj: Any, known_values: Iterable[str] = ()) -> Any:
        """Redacts any JSON-like structure. Values under PII field names are tokenised
        whole; every other string goes through text redaction."""
        if not self.enabled:
            return obj
        known_values = list(known_values)
        if isinstance(obj, dict):
            out = {}
            for k, v in obj.items():
                if isinstance(k, str) and self.is_pii_field(k) and v not in (None, "", [], {}):
                    out[k] = [self.token(k, str(x)) for x in v] if isinstance(v, list) else self.token(k, str(v))
                else:
                    out[k] = self.redact(v, known_values)
            return out
        if isinstance(obj, (list, tuple, set)):
            return [self.redact(v, known_values) for v in obj]
        if isinstance(obj, str):
            return self.redact_text(obj, known_values)
        return obj

    def known_values(self, *records: Any) -> set[str]:
        """Collects configured PII field values (at any depth) from records, so they
        can be scrubbed from free text where patterns cannot find them."""
        wanted = {f.lower() for f in self.config.known_value_fields}
        split = {f.lower() for f in self.config.split_known_fields}
        values: set[str] = set()

        def walk(obj: Any) -> None:
            if isinstance(obj, dict):
                for k, v in obj.items():
                    key = k.lower() if isinstance(k, str) else k
                    if key in wanted and isinstance(v, (str, list)):
                        for item in v if isinstance(v, list) else [v]:
                            if isinstance(item, str) and item.strip():
                                values.add(item.strip())
                                if key in split:
                                    values.update(p for p in re.split(r"[\s,]+", item) if p)
                    else:
                        walk(v)
            elif isinstance(obj, (list, tuple)):
                for v in obj:
                    walk(v)

        for r in records:
            if isinstance(r, str):
                if self.config.first_line_name_heuristic:
                    values.update(first_line_name(r))
            else:
                walk(r)
        return {v for v in values if len(v) >= self.config.min_known_value_length}


def first_line_name(text: str) -> set[str]:
    for line in text.splitlines():
        line = line.strip()
        if line:
            if _NAME_LINE.match(line):
                return {line, *line.split()}
            return set()
    return set()
