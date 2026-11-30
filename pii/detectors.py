

import re
from dataclasses import dataclass
from typing import Callable


def luhn_ok(number: str) -> bool:
    digits = [int(d) for d in number if d.isdigit()]
    if not 13 <= len(digits) <= 19:
        return False
    total = 0
    for i, d in enumerate(reversed(digits)):
        if i % 2:
            d *= 2
            if d > 9:
                d -= 9
        total += d
    return total % 10 == 0


def phone_ok(match: str) -> bool:
    return 9 <= sum(c.isdigit() for c in match) <= 15


@dataclass(frozen=True)
class Detector:
    """A pattern detector. If the regex has a named group `v`, only that group is replaced."""
    kind: str
    pattern: re.Pattern
    validator: Callable[[str], bool] | None = None


# Order matters: emails/URLs are removed before patterns that could match fragments of them.
BUILTIN_DETECTORS: dict[str, Detector] = {
    "email": Detector("EMAIL", re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")),
    "profile_url": Detector("PROFILE_URL", re.compile(
        r"(?i)\b(?:https?://)?(?:www\.)?(?:linkedin\.com/in|github\.com|xing\.com/profile|gitlab\.com)/[\w\-./%]+")),
    "iban": Detector("IBAN", re.compile(r"\b[A-Z]{2}\d{2}(?:\s?[A-Z0-9]{4}){2,7}(?:\s?[A-Z0-9]{1,4})?\b")),
    "card": Detector("CARD", re.compile(r"\b(?:\d[ -]?){12,18}\d\b"), luhn_ok),
    "dob": Detector("DOB", re.compile(
        r"(?i)\b(?:date of birth|geburtsdatum|date de naissance|data di nascita|born on|born|d\.o\.b\.|dob)"
        r"\s*[:\-]?\s*(?:on\s+)?(?P<v>"
        r"\d{1,2}[./-]\d{1,2}[./-]\d{2,4}|\d{4}-\d{2}-\d{2}"
        r"|\d{1,2}(?:st|nd|rd|th)?\.?\s+[A-Za-z]{3,9}\.?,?\s+\d{4}|[A-Za-z]{3,9}\.?\s+\d{1,2}(?:st|nd|rd|th)?,?\s+\d{4})")),
    "national_id": Detector("NATIONAL_ID", re.compile(
        r"\b[A-CEGHJ-PR-TW-Z]{2}\s?\d{2}\s?\d{2}\s?\d{2}\s?[A-D]\b|\b\d{3}-\d{2}-\d{4}\b")),
    "phone": Detector("PHONE", re.compile(r"(?<![\w+])(?:\+|00|0|\()[\d \t().\-/]{7,}\d(?!\w)"), phone_ok),
    "address": Detector("ADDRESS", re.compile(
        r"\b\d{1,5}\s+(?:[A-Z][\w.'-]*\s){0,3}(?:Street|St\.|Road|Rd\.|Avenue|Ave\.|Lane|Drive|Rue|Via|Calle)\b"
        r"|\b[A-ZÄÖÜ][\wäöüß-]*(?:straße|strasse|str\.|weg|platz|allee|gasse)\s+\d{1,4}[a-z]?\b"
        r"|\b(?:Via|Viale|Piazza|Corso|Rue|Calle|Avenida|Rua)\s+[A-Z][\w' ]{1,30}?\s*,?\s*\d{1,4}\b")),
    "postcode": Detector("POSTCODE", re.compile(r"\b[A-Z]{1,2}\d[A-Z\d]?\s\d[A-Z]{2}\b")),
    "ip": Detector("IP", re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}\b")),
}

_FLAGS = {"i": re.IGNORECASE, "m": re.MULTILINE, "s": re.DOTALL}


def compile_custom(name: str, pattern: str, flags: str = "") -> Detector:
    f = 0
    for c in flags:
        f |= _FLAGS[c]
    return Detector(name.upper(), re.compile(pattern, f))
