"""Requests, responses and the dispatcher: finds the route, checks who calls it, and turns the result into a response."""

from __future__ import annotations

import csv
import io
import json
import logging
import sqlite3
import threading
import time
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable
from urllib.parse import parse_qs, urlparse

from . import scim, trace, typestate
from .access import admits
from .db import WebDB

if TYPE_CHECKING:
    from .server import App

log = logging.getLogger("rrm.web")
STATIC_DIR = Path(__file__).parent / "static"
STATIC_FILES = {"/": ("index.html", "text/html; charset=utf-8"), "/app.js": ("app.js", "text/javascript; charset=utf-8"),
                "/style.css": ("style.css", "text/css; charset=utf-8"),
                "/i18n.js": ("i18n.js", "text/javascript; charset=utf-8")}
MAX_API_BODY = 1 << 20
COOKIE = "rrm_session"
SCIM_TYPE = "application/scim+json"


class ApiError(Exception):
    def __init__(self, status: int, message: str, scim_type: str = "") -> None:
        super().__init__(message)
        self.status, self.message, self.scim_type = status, message, scim_type


class Redirect:
    def __init__(self, url: str, cookies: list[str] | None = None) -> None:
        self.url, self.cookies = url, cookies or []


class Text:
    """Non-JSON response body; `filename` makes browsers download it."""

    def __init__(self, body: str, content_type: str, filename: str = "") -> None:
        self.body, self.content_type, self.filename = body.encode(), content_type, filename


def csv_text(header: list[str], rows: list[list[Any]], filename: str) -> Text:
    out = io.StringIO()
    w = csv.writer(out)
    w.writerow(header)
    for r in rows:  # a leading = + - @ would be run as a formula by spreadsheets
        w.writerow([f"'{v}" if isinstance(v, str) and v[:1] in "=+-@\t\r" else v for v in r])
    return Text(out.getvalue(), "text/csv; charset=utf-8", filename)


class Status:
    """A JSON result with a status other than 200 (None body: no content)."""

    def __init__(self, status: int, body: Any) -> None:
        self.status, self.body = status, body


class Stream:
    """Server-sent events: one `data: {}` per database change (the page then re-fetches), pings in between.

    Ends after `max_seconds` or at shutdown; EventSource reconnects and so re-authenticates.
    """

    def __init__(self, db: WebDB, closing: threading.Event, release: Callable[[], None], max_seconds: float = 3600.0) -> None:
        self.db, self.closing, self.release, self.max_seconds = db, closing, release, max_seconds

    def run(self, h: Handler) -> None:
        try:
            h.send_response(200)
            for k, v in (("Content-Type", "text/event-stream"), ("Cache-Control", "no-store"), ("X-Accel-Buffering", "no"),
                         ("X-Content-Type-Options", "nosniff")):
                h.send_header(k, v)
            h.end_headers()
            h.close_connection = True
            h.wfile.write(b"retry: 3000\n\n")
            h.wfile.flush()
            seen, idle, end = self.db.wait_change(-1, 0), 0, time.monotonic() + self.max_seconds
            while not self.closing.is_set() and time.monotonic() < end:
                now = self.db.wait_change(seen, 1.0)
                idle = 0 if now != seen else idle + 1
                if now != seen or idle >= 15:
                    h.wfile.write(b"data: {}\n\n" if now != seen else b": ping\n\n")
                    h.wfile.flush()
                    idle = 0
                seen = now
        except sqlite3.ProgrammingError:  # shutdown closed the database while this stream was waiting for a change
            if not self.closing.is_set():
                raise
        finally:
            self.release()


def integer(value: str | None, default: int, lo: int = 0, hi: int = 1000) -> int:
    try:
        return max(lo, min(hi, int(value))) if value not in (None, "") else default
    except ValueError:
        raise ApiError(400, "expected an integer") from None


class Request:
    def __init__(self, handler: Handler) -> None:
        self.h, self.db = handler, handler.app.db
        self.method = handler.command
        parsed = urlparse(handler.path)
        self.path = parsed.path
        self.query = {k: v[0] for k, v in parse_qs(parsed.query).items()}
        self.headers = handler.headers
        self.ip = handler.app.client_ip(handler.client_address[0], handler.headers.get("X-Forwarded-For", ""))
        self.user: dict[str, Any] | None = None
        self.set_cookie = ""
        self.via_token = False  # authenticated with an API token instead of a session cookie
        self._body: bytes | None = None
        cookie = handler.headers.get("Cookie", "")
        self.cookie_token = next((p.split("=", 1)[1] for p in (x.strip() for x in cookie.split(";"))
                                  if p.startswith(f"{COOKIE}=")), "")

    def body(self, limit: int = MAX_API_BODY) -> bytes:
        if self._body is None:
            try:
                n = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                raise ApiError(400, "bad Content-Length") from None
            if n > limit:
                raise ApiError(413, "request body too large")
            self._body = self.h.rfile.read(n)
        return self._body

    def json(self) -> dict[str, Any]:
        try:
            data = json.loads(self.body() or b"{}")
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise ApiError(400, "body must be valid JSON") from None
        if not isinstance(data, dict):
            raise ApiError(400, "body must be a JSON object")
        return data


class Handler(BaseHTTPRequestHandler):
    server_version = "rrm-web"
    app: App  # set on the subclass created by make_server

    def log_message(self, fmt: str, *args: Any) -> None:
        log.info("%s %s", self.address_string(), fmt % args)

    def _send(self, status: int, payload: bytes, ctype: str, extra: dict[str, Any] | None = None) -> None:
        self.send_response(status)
        self.send_header("X-Request-Id", trace.current.get())
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy", "default-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'")
        self.send_header("Cache-Control", "no-store")
        for k, v in (extra or {}).items():
            for one in (v if isinstance(v, list) else [v]):
                self.send_header(k, one)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(payload)

    def _json(self, status: int, obj: Any, cookie: str = "") -> None:
        self._send(status, json.dumps(obj).encode(), "application/json", {"Set-Cookie": cookie} if cookie else None)

    def _dispatch(self) -> None:
        trace.current.set(trace.accept(self.headers.get("X-Request-Id")))
        req = Request(self)
        try:
            if self.command in ("GET", "HEAD") and req.path in STATIC_FILES:
                name, ctype = STATIC_FILES[req.path]
                return self._send(200, (STATIC_DIR / name).read_bytes(), ctype)
            allowed_methods = set()
            for route in self.app.routes:
                m = route.pattern.match(req.path)
                if not m:
                    continue
                allowed_methods.add(route.method)
                if route.method != self.command:
                    continue
                if route.role != "public":
                    bearer = req.headers.get("Authorization", "")
                    if bearer.startswith("Bearer rrm_"):
                        req.user, req.via_token = self.app.db.token_user(bearer[7:]), True
                    else:
                        req.user = self.app.db.session_user(req.cookie_token)
                    if not req.user:
                        raise ApiError(401, "authentication required")
                    if not admits(req, route, m.groups()):
                        raise ApiError(403, f"requires the {route.role} role")
                if self.command != "GET" and req.path.startswith("/api/") and req.headers.get("X-Requested-With") != "rrm" and not req.via_token:
                    raise ApiError(403, "missing X-Requested-With header")  # CSRF guard; SameSite=Strict is the first layer
                result = route.fn(req, *m.groups())
                if isinstance(result, Stream):
                    return result.run(self)
                if isinstance(result, Redirect):
                    return self._send(302, b"", "text/plain", {"Location": result.url, "Set-Cookie": result.cookies})
                if isinstance(result, Text):
                    extra = {"Content-Disposition": f'attachment; filename="{result.filename}"'} if result.filename else None
                    return self._send(200, result.body, result.content_type, extra)
                if isinstance(result, Status):
                    return self._send(result.status, json.dumps(result.body).encode() if result.body is not None else b"", SCIM_TYPE)
                if req.path.startswith("/scim/"):
                    return self._send(200, json.dumps(result).encode(), SCIM_TYPE)
                return self._json(200, result, req.set_cookie)
            if allowed_methods:
                raise ApiError(405, "method not allowed")
            raise ApiError(404, "not found")
        except typestate.NotFound as exc:
            self._json(404, {"error": str(exc)})
        except typestate.WrongState as exc:
            self._json(409, {"error": str(exc)})
        except ApiError as exc:
            if req.path.startswith("/scim/"):
                self._send(exc.status, json.dumps(scim.error_body(exc.status, exc.message, exc.scim_type)).encode(), SCIM_TYPE)
            else:
                self._json(exc.status, {"error": exc.message})
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception:
            log.exception("unhandled error for %s %s", self.command, self.path)
            self._json(500, {"error": "internal server error"})

    do_GET = do_POST = do_PUT = do_PATCH = do_DELETE = do_HEAD = _dispatch
