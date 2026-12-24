from __future__ import annotations  # WORKAROUND: macOS hooks run python3 3.9; drop with 3.9 support

import re

MASK = "[MASKED]"
SECRET_NAME = r"(?:api[_-]?key|secret(?:[_-]?key)?|access[_-]?key|private[_-]?key|token|passw(?:or)?d|credentials?)"
FORMATS = [
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?(?:-----END [A-Z ]*PRIVATE KEY-----|\Z)", re.S),
    re.compile(r"\b(?:sk|pk|rk)[-_][A-Za-z0-9_-]{16,}"),
    re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,})"),
    re.compile(r"\b(?:AKIA|ASIA)[A-Z0-9]{16}\b"),
    re.compile(r"\bAIza[A-Za-z0-9_-]{30,}"),
    re.compile(r"\bxox[a-z]-[A-Za-z0-9-]{10,}"),
    re.compile(r"\b\d{8,10}:AA[A-Za-z0-9_-]{30,}"),
    re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]+"),
]
AUTH_SCHEME = re.compile(r"\b(Bearer|Basic)((?:\s|%20)+)[A-Za-z0-9+/=._~-]{12,}", re.I)
URL_PASSWORD = re.compile(r"(\b[a-z][a-z0-9+.-]*://[^\s:/@]*:)[^\s/@]+(@)", re.I)
ASSIGNMENT = re.compile(
    rf"([A-Za-z0-9_.-]*{SECRET_NAME})([\"'\\]*\s*[:=]\s*[\"'\\]*)(?![$<(\[{{])[^\s\"'\\,;)}}]{{8,}}", re.I
)
SECRET_KEY = re.compile(rf"(?:^|.*[_.-]|.*[a-z](?=[A-Z])){SECRET_NAME}$|^authorization$", re.I)


def mask_text(text: str) -> str:
    for pattern in FORMATS:
        text = pattern.sub(MASK, text)
    text = AUTH_SCHEME.sub(rf"\1\2{MASK}", text)
    text = URL_PASSWORD.sub(rf"\1{MASK}\2", text)
    return ASSIGNMENT.sub(rf"\1\2{MASK}", text)


def mask(value):
    if isinstance(value, str):
        return mask_text(value)
    if isinstance(value, list):
        return [mask(item) for item in value]
    if isinstance(value, dict):
        return {
            mask_text(key): MASK if isinstance(item, str) and item and SECRET_KEY.match(key) else mask(item)
            for key, item in value.items()
        }
    return value
