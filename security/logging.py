"""Keeping secrets and case content out of the logs.

Logs are copied further than the database is: to a terminal, a file, a
collector, a ticket. So the logging rule is stricter than the storage rule —
**nothing a user typed, uploaded or was sent may be written to a log**, and a
credential must not survive in one even by accident.

Two filters do the mechanical part:

* `AccessLogFilter` strips the query string from uvicorn's access line. A
  search suggestion arrives as `GET /search/suggest?q=...`, and what a lawyer
  searches for is confidential on its face. It also masks the token in an
  invitation link's path, which is a credential.
* `RedactionFilter` scrubs what should never be there but is easy to print by
  mistake: an `Authorization` value, a session cookie, a password or key in a
  `name=value` pair, an email address.

The other half is not mechanical: do not pass a query, a prompt, a draft or a
document to a logger in the first place. `scratchpad/logging_check.py` scans
for that.
"""
from __future__ import annotations

import logging
import re

_SUBSTITUTIONS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"(?i)\b(authorization|proxy-authorization)\b\s*[:=]\s*(bearer\s+)?[^\s,;'\"]+"), r"\1=<redacted>"),
    (re.compile(r"(?i)\b(set-cookie|cookie)\b\s*[:=]\s*[^\r\n]+"), r"\1=<redacted>"),
    (re.compile(r"\bmadhav_(session|external|context)=[^;\s'\"]+"), r"madhav_\1=<redacted>"),
    (re.compile(r"(?i)\b(password|passwd|secret|api[_-]?key|access[_-]?token|refresh[_-]?token|totp[_-]?secret)"
                r"\b(\s*[=:]\s*)[^\s,;'\"]+"), r"\1\2<redacted>"),
    (re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b"), "<email>"),
    (re.compile(r"\brzp_(live|test)_[A-Za-z0-9]+"), r"rzp_\1_<redacted>"),
    # An Indian mobile number, with or without the country code.
    (re.compile(r"(?<![\w.])(?:\+91[\s-]?|0)?[6-9]\d{4}[\s-]?\d{5}(?![\w.])"), "<phone>"),
)

#: Paths whose last segment is a credential: whoever holds it can act on it.
_TOKEN_PATHS = re.compile(r"^(/invitations/)[^/?\s]+")


_TRACEBACKS = logging.Formatter()


def redact(text: str) -> str:
    for pattern, replacement in _SUBSTITUTIONS:
        text = pattern.sub(replacement, text)
    return text


class RedactionFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        try:
            message = record.getMessage()
        except Exception:
            return True
        cleaned = redact(message)
        if cleaned != message:
            record.msg, record.args = cleaned, ()
        # A traceback ends with the exception's own text, which is the same
        # text the message was just cleaned of. A formatter prints `exc_text`
        # when it is already set, so it is rendered here, once, and cleaned.
        if record.exc_info and not record.exc_text:
            try:
                record.exc_text = redact(_TRACEBACKS.formatException(record.exc_info))
            except Exception:
                record.exc_text = None
        elif record.exc_text:
            record.exc_text = redact(record.exc_text)
        return True


class AccessLogFilter(logging.Filter):
    """uvicorn's access record: (client, method, full path, http version, status)."""

    def filter(self, record: logging.LogRecord) -> bool:
        args = record.args
        if isinstance(args, tuple) and len(args) >= 3 and isinstance(args[2], str):
            path, mark, _query = args[2].partition("?")
            masked = _TOKEN_PATHS.sub(r"\1<token>", path)
            if mark or masked != path:
                record.args = (*args[:2], masked + ("?<redacted>" if mark else ""), *args[3:])
        return True


_installed = False


def install() -> None:
    """Attach the filters once. Safe to call again."""
    global _installed
    if _installed:
        return
    _installed = True
    redaction = RedactionFilter()
    root = logging.getLogger()
    root.addFilter(redaction)
    for handler in root.handlers:
        handler.addFilter(redaction)
    for name in ("uvicorn", "uvicorn.error", "uvicorn.access", "madhav"):
        logging.getLogger(name).addFilter(redaction)
    logging.getLogger("uvicorn.access").addFilter(AccessLogFilter())
