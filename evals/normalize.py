

import re
import unicodedata
from typing import Any, Iterable

try:
    from rapidfuzz import fuzz

    def similarity(a: str, b: str) -> float:
        return fuzz.token_sort_ratio(a, b) / 100.0
except ImportError:  # pragma: no cover
    from difflib import SequenceMatcher

    def similarity(a: str, b: str) -> float:
        return SequenceMatcher(None, " ".join(sorted(a.split())), " ".join(sorted(b.split()))).ratio()

_MONTHS = {m: i for i, m in enumerate(
    ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"], 1)}
_PRESENT = {"present", "current", "now", "today", "heute", "ongoing", "actuel", "attuale"}


def norm_text(value: Any, drop_words: Iterable[str] = ()) -> str:
    s = unicodedata.normalize("NFKD", str(value if value is not None else "")).encode("ascii", "ignore").decode()
    s = re.sub(r"[^\w\s+#]", " ", s.casefold())
    drop = list(drop_words)
    if drop:
        s = re.sub(r"\b(" + "|".join(map(re.escape, drop)) + r")\b", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def norm_date(value: Any) -> str:
    s = str(value or "").strip().lower()
    if not s:
        return ""
    if s in _PRESENT:
        return "present"
    if m := re.fullmatch(r"(\d{4})[-/.](\d{1,2})(?:[-/.]\d{1,2})?", s):
        return f"{m[1]}-{int(m[2]):02d}"
    if m := re.fullmatch(r"(\d{1,2})[-/.](\d{4})", s):
        return f"{m[2]}-{int(m[1]):02d}"
    if m := re.fullmatch(r"([a-z]{3})[a-z]*\.?\s+(\d{4})", s):
        if m[1] in _MONTHS:
            return f"{m[2]}-{_MONTHS[m[1]]:02d}"
    if m := re.fullmatch(r"(\d{4})", s):
        return m[1]
    return s


def norm_phone(value: Any) -> str:
    digits = re.sub(r"\D", "", str(value or ""))
    return digits[-9:] if len(digits) >= 9 else digits


def is_empty(value: Any) -> bool:
    return value is None or (isinstance(value, (str, list, dict, tuple, set)) and len(value) == 0) or (
        isinstance(value, str) and not value.strip())


def get_path(obj: Any, path: str) -> Any:
    """`a.b`, `items[].name` (returns a flat list), `items[0].name`."""
    parts = re.findall(r"[^.\[\]]+|\[\d*\]", path)
    current: list[Any] = [obj]
    fan_out = False
    for part in parts:
        nxt: list[Any] = []
        if part == "[]":
            fan_out = True
            for c in current:
                if isinstance(c, list):
                    nxt.extend(c)
        elif part.startswith("["):
            idx = int(part[1:-1])
            nxt = [c[idx] for c in current if isinstance(c, list) and len(c) > idx]
        else:
            nxt = [c.get(part) for c in current if isinstance(c, dict)]
        current = nxt
    if fan_out:
        return [c for c in current if c is not None]
    return current[0] if current else None
