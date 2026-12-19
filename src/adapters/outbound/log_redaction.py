"""Utilities for masking secrets and tokens in outbound adapter error messages."""

import re

_SECRET_PATTERNS = (
    re.compile(r"(api[_-]?key\s*[:=]\s*)['\"]?[\w\-]{12,}", re.IGNORECASE),
    re.compile(r"(password\s*[:=]\s*)['\"]?\S+", re.IGNORECASE),
    re.compile(r"(Bearer\s+)[\w\-\.]+", re.IGNORECASE),
    re.compile(r"(AIza)[0-9A-Za-z_\-]{10,}"),
    re.compile(r"(ntn_|secret_)[0-9A-Za-z]{12,}"),
)


def redact(text: str) -> str:
    """Masks API keys, bearer tokens, and passwords in error strings."""
    sanitized = text
    for pattern in _SECRET_PATTERNS:
        sanitized = pattern.sub(r"\1[REDACTED]", sanitized)
    return sanitized
