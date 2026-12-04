"""Application logging setup honoring ``log_format`` (#361) and ``log_level`` (#993).

``text`` (the default) keeps the human-readable single-line format; ``json`` emits
one structured JSON object per record. Both modes **redact** the final output —
``env_``/``session_``/``cse_`` ids, bare UUIDs, and listed token shapes are masked in
either format — by running the same :mod:`clauster.redact` passes the WebSocket log
stream uses; that module's shape allow-list bounds what "token" covers. Configures the
root logger so application *and* propagated server (uvicorn) records share the chosen
format, at the severity :data:`LogLevel` names (``info`` unless ``log_level`` says
otherwise).
"""

from __future__ import annotations

import json
import logging
from contextvars import ContextVar
from typing import Literal

from . import redact

#: ``(socket_addr, client_ip)`` for the request being served, set only when a trusted proxy
#: reported the client in ``X-Forwarded-For`` (TASK-594). ``socket_addr`` is uvicorn's own
#: ``"host:port"`` rendering of the socket peer, so :class:`ForwardedClientFilter` rewrites a
#: record only when its client argument is exactly that peer.
forwarded_client: ContextVar[tuple[str, str] | None] = ContextVar(
    "clauster_forwarded_client", default=None
)

#: The uvicorn loggers whose request lines open with the client address: the HTTP access
#: line, and the WebSocket accept/reject lines (logged on ``uvicorn.error``).
_CLIENT_ADDR_LOGGERS = ("uvicorn.access", "uvicorn.error")


class ForwardedClientFilter(logging.Filter):
    """Show a proxied request's client as ``<client> via <socket peer>`` in uvicorn's lines.

    uvicorn renders the client from ``scope["client"]``, which stays the socket peer
    (``proxy_headers`` is off so the ``trusted_ips`` gates keep seeing the real peer). This
    rewrites only the log record, and only when :data:`forwarded_client` is set for the
    request and the record's first argument is exactly that socket peer. The peer stays in
    the line, so the log still names the hop that actually connected.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        """Rewrite the client argument in place; never drop the record."""
        current = forwarded_client.get()
        args = record.args
        if current is not None and isinstance(args, tuple) and args and args[0] == current[0]:
            record.args = (f"{current[1]} via {current[0]}", *args[1:])
        return True


def _redact(text: str) -> str:
    r"""Strip secrets/ids from a log string (the same pass the live stream uses).

    Delegates to :func:`redact.redact_for_disk` rather than re-composing the passes here:
    a rendered log record is a multi-line chunk (message + traceback), and hand-composing
    them is what let this path miss the cut-anchored mask that closed the escape-weld leak
    (#1379). One call site, one pipeline, nothing to drift.
    """
    return redact.redact_for_disk(text)


class RedactingTextFormatter(logging.Formatter):
    """Human-readable formatter that redacts the fully-rendered line (message + trace)."""

    def format(self, record: logging.LogRecord) -> str:
        """Render the record, then redact the whole line so nothing secret survives."""
        return _redact(super().format(record))


class JsonFormatter(logging.Formatter):
    """One redacted JSON object per record: time, level, logger, message (+ exc/stack)."""

    def format(self, record: logging.LogRecord) -> str:
        """Build the structured record, redacting the message and any traceback text."""
        payload: dict[str, object] = {
            "time": self.formatTime(record, datefmt="%Y-%m-%dT%H:%M:%S"),
            "level": record.levelname,
            # Logger names are static module paths today, but redact for symmetry with the
            # text formatter (which redacts the whole line) and to defend a future dynamic
            # logger name.
            "logger": _redact(record.name),
            "message": _redact(record.getMessage()),
        }
        if record.exc_info:
            payload["exc_info"] = _redact(self.formatException(record.exc_info))
        if record.stack_info:
            payload["stack_info"] = _redact(self.formatStack(record.stack_info))
        return json.dumps(payload, ensure_ascii=False)


_TEXT_FORMAT = "%(asctime)s %(levelname)s %(name)s: %(message)s"

#: The configurable severities (``log_level``). Deliberately a subset of the stdlib's:
#: ``critical`` would hide startup/lifecycle errors, and ``notset`` is not a level.
#: The names double as uvicorn's own ``log_level`` values, so one config key sets both.
LogLevel = Literal["debug", "info", "warning", "error"]

LOG_LEVELS: dict[str, int] = {
    "debug": logging.DEBUG,
    "info": logging.INFO,
    "warning": logging.WARNING,
    "error": logging.ERROR,
}


def setup_logging(
    log_format: Literal["text", "json"] = "text", *, level: LogLevel | int = logging.INFO
) -> None:
    """Configure the root logger with a single redacting handler for ``log_format``.

    Idempotent: replaces any existing root handlers so a re-run (e.g. tests) doesn't
    stack duplicates. ``json`` selects :class:`JsonFormatter`; anything else uses the
    human text format. Both formatters run the same redaction passes, so neither mode can
    leak an ``env_``/``session_``/``cse_`` id, a bare UUID, or a listed token shape (see
    :mod:`clauster.redact` for what the shape allow-list does *not* catch).

    ``level`` takes either a :data:`LogLevel` name (what ``log_level`` holds) or a raw
    stdlib level int. Redaction is applied by the formatter, so raising the level to
    ``debug`` widens *what* is logged without widening what may leak into a line.

    Also installs :class:`ForwardedClientFilter` (once) on uvicorn's request loggers, so a
    request from an ``auth.trusted_proxies`` peer logs the client that proxy reported.
    """
    handler = logging.StreamHandler()
    handler.setFormatter(
        JsonFormatter() if log_format == "json" else RedactingTextFormatter(_TEXT_FORMAT)
    )
    root = logging.getLogger()
    root.handlers[:] = [handler]
    root.setLevel(LOG_LEVELS[level] if isinstance(level, str) else level)
    for name in _CLIENT_ADDR_LOGGERS:
        logger = logging.getLogger(name)
        if not any(isinstance(f, ForwardedClientFilter) for f in logger.filters):
            logger.addFilter(ForwardedClientFilter())
