"""Request/trace ids: one id follows a request through its log lines and on to the job a webhook queued."""

from __future__ import annotations

import logging
import re
import uuid
from contextvars import ContextVar

current: ContextVar[str] = ContextVar("rrm_trace", default="")
_OK = re.compile(r"[A-Za-z0-9._-]{1,64}")


def new() -> str:
    return uuid.uuid4().hex[:16]


def accept(supplied: str | None) -> str:
    """Reuse a caller's X-Request-Id when it is short and harmless (it ends up in logs), else make one."""
    return supplied if supplied and _OK.fullmatch(supplied) else new()


class Filter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        record.trace_id = current.get() or "-"
        return True
