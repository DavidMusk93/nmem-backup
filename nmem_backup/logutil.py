"""Logging with secret redaction.

Logs are the most common place a token leaks: URLs with ``?token=``, curl
commands in error strings, or a traceback that embeds a header. Everything that
looks like a credential is scrubbed before it reaches stdout or the log file.
"""

from __future__ import annotations

import os
import re
import sys
import threading
import time

_SECRETS: set[str] = set()
_LOCK = threading.Lock()

_PATTERNS = (
    re.compile(r"(?i)(bearer\s+)[A-Za-z0-9._~+/=-]{8,}"),
    re.compile(r"(?i)([?&](?:token|access_token|api_key|apikey)=)[^&\s\"']+"),
    re.compile(r"(?i)(\"?(?:token|secret|password|api_key)\"?\s*[:=]\s*\"?)[^\s\",}]+"),
    re.compile(r"\bost_[A-Za-z0-9]{16,}\b"),
    re.compile(r"\b[0-9a-f]{64}\b"),  # bare ostore root token shape
)

_LOGFILE: str | None = None


def register_secret(value: str | None) -> None:
    if value and len(value) >= 8:
        with _LOCK:
            _SECRETS.add(value)


def redact(text: str) -> str:
    if not text:
        return text
    with _LOCK:
        secrets = tuple(_SECRETS)
    for secret in secrets:
        text = text.replace(secret, "<redacted>")
    for pattern in _PATTERNS:
        text = pattern.sub(lambda m: (m.group(1) if m.lastindex else "") + "<redacted>", text)
    return text


def configure(log_path: str | None) -> None:
    global _LOGFILE
    _LOGFILE = os.path.expanduser(log_path) if log_path else None


def log(message: str, echo: bool = True) -> None:
    line = "%s %s" % (time.strftime("%F %T"), redact(message))
    if echo:
        print(line, flush=True)
    if _LOGFILE:
        try:
            os.makedirs(os.path.dirname(_LOGFILE) or ".", mode=0o700, exist_ok=True)
            fd = os.open(_LOGFILE, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
            with os.fdopen(fd, "a") as fh:
                fh.write(line + "\n")
        except OSError as exc:  # never let logging break a backup
            if echo:
                print("log write failed: %s" % exc, file=sys.stderr, flush=True)
