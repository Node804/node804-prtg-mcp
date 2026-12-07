"""Secret-redaction helpers for error messages and log lines.

PRTG secrets that can leak into exception text or logs:
  - the API key as a query parameter (``apitoken=...``) when PRTG_AUTH=query,
  - the API key as a header (``Authorization: Bearer ...``),
  - legacy ``passhash=`` / ``password=`` query parameters.

Every code path that turns an exception into a tool response or a log line
runs the text through :func:`redact_secrets`.
"""

from __future__ import annotations

import re
from typing import Final

REDACTED: Final = "***REDACTED***"

_PATTERNS: Final = (
    re.compile(
        r"(?P<name>apitoken|passhash|password|pwd)(?P<sep>['\"]?\s*[:=]\s*['\"]?)(?P<val>[^\s'\"<>&,]+)",
        re.IGNORECASE,
    ),
    re.compile(
        r"(?P<name>authorization)(?P<sep>['\"]?\s*[:=]\s*['\"]?(?:bearer|basic)\s+)(?P<val>[A-Za-z0-9+/=._\-]{4,})",
        re.IGNORECASE,
    ),
)


def redact_secrets(text: str, *extra_secrets: str) -> str:
    """Strip API keys, auth headers and passwords from ``text``.

    ``extra_secrets`` are literal values (e.g. the configured API key) that are
    replaced wherever they appear, whatever surrounds them.
    """
    if not text:
        return text
    for secret in extra_secrets:
        if secret and len(secret) >= 4:
            text = text.replace(secret, REDACTED)
    for pattern in _PATTERNS:
        text = pattern.sub(lambda m: f"{m.group('name')}{m.group('sep')}{REDACTED}", text)
    return text


def redact_exception(exc: BaseException, *extra_secrets: str) -> str:
    """Render an exception as a redacted string; falls back to the class name."""
    return redact_secrets(str(exc), *extra_secrets) or exc.__class__.__name__


__all__ = ["REDACTED", "redact_exception", "redact_secrets"]
