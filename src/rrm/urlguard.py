"""Outbound HTTP guard: http(s) only, never link-local (cloud metadata), optionally never private networks.

Every request the server makes to an admin-supplied URL (forges, webhooks, OIDC, models) goes through `urlopen`, and so does each redirect.
`private` says whether private networks may be reached: False for an address a project admin entered, True for a model address
a global admin or the operator chose, None for the server's --block-private-urls setting (everything else).

The name is looked up once, when connecting, and the connection goes to an address that was checked: a DNS answer that changes
later (rebinding) has no effect. Through an HTTP proxy (http_proxy, https_proxy) only the proxy's own lookup counts, so there
the check before the request is all we can do.
"""

from __future__ import annotations

import functools
import ipaddress
import socket
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

_block_private = False  # process-wide, set once at startup


def configure(*, block_private: bool) -> None:
    global _block_private
    _block_private = block_private


def _bad(addr: str, private: bool | None) -> str:
    ip = ipaddress.ip_address(addr.split("%")[0])
    ip = ip.ipv4_mapped or ip if isinstance(ip, ipaddress.IPv6Address) else ip
    if ip.is_link_local or ip.is_multicast or (ip.is_unspecified and not private):
        return "link-local, unspecified and multicast addresses are never allowed"
    if (_block_private if private is None else not private) and (not ip.is_global or ip.is_reserved):
        return "private and loopback addresses are blocked" + (" (--block-private-urls)" if private is None else "")
    return ""


def check(url: str, *, resolve: bool = True, private: bool | None = None) -> None:
    """Raise ValueError when `url` may not be requested. `resolve=False` checks the scheme and literal addresses only."""
    parts = urllib.parse.urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise ValueError("the URL must be http:// or https:// with a host")
    host = urllib.parse.unquote(parts.hostname)  # as urllib does before it connects
    try:
        addrs = [host]
        ipaddress.ip_address(host.split("%")[0])
    except ValueError:
        addrs = []
        if resolve:
            try:
                addrs = [str(i[4][0]) for i in socket.getaddrinfo(host, parts.port or 443, proto=socket.IPPROTO_TCP)]
            except OSError:
                pass  # unresolvable: the request itself will fail with a clearer error
    for a in addrs:
        if reason := _bad(a, private):
            raise ValueError(f"{host}: {reason}")


def _connect(private: bool | None, address: tuple[str, int], *args: Any) -> socket.socket:
    """socket.create_connection, but only to addresses that pass the check."""
    host, port = address
    try:
        addrs = [str(i[4][0]) for i in socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)]
    except UnicodeError as exc:  # not a valid host name
        raise OSError(f"{host}: {exc}") from None
    for a in addrs:
        if reason := _bad(a, private):
            raise OSError(f"{host}: {reason}")
    error = OSError(f"{host}: no address found")
    for a in addrs:
        try:
            return socket.create_connection((a, port), *args)
        except OSError as exc:
            error = exc
    raise error


class _Guarded(urllib.request.AbstractHTTPHandler):
    def __init__(self, private: bool | None) -> None:
        super().__init__()
        self.private = private

    def do_open(self, http_class: Any, req: Any, **kwargs: Any) -> Any:
        if req.has_proxy() or req._tunnel_host:  # the connection goes to the operator's proxy, which may be private
            try:
                check(req.full_url, private=self.private)
            except ValueError as exc:
                raise urllib.error.URLError(str(exc)) from None
            return super().do_open(http_class, req, **kwargs)

        def connection(*args: Any, **kw: Any) -> Any:
            conn = http_class(*args, **kw)
            conn._create_connection = functools.partial(_connect, self.private)  # TLS still checks the name, not the address
            return conn
        return super().do_open(connection, req, **kwargs)


class _HTTP(_Guarded, urllib.request.HTTPHandler):
    pass


class _HTTPS(_Guarded, urllib.request.HTTPSHandler):
    pass


class _Redirects(urllib.request.HTTPRedirectHandler):
    def __init__(self, private: bool | None) -> None:
        self.private = private

    def redirect_request(self, req: Any, fp: Any, code: int, msg: str, headers: Any, newurl: str) -> Any:
        try:
            check(urllib.parse.urljoin(req.full_url, newurl), resolve=False, private=self.private)
        except ValueError as exc:
            raise urllib.error.URLError(f"redirect refused: {exc}") from None
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _opener(private: bool | None) -> urllib.request.OpenerDirector:
    return urllib.request.build_opener(_HTTP(private), _HTTPS(private), _Redirects(private))


_openers = {private: _opener(private) for private in (None, True, False)}


def urlopen(req: urllib.request.Request | str, timeout: float = 30, *, private: bool | None = None) -> Any:
    url = req if isinstance(req, str) else req.full_url
    try:
        check(url, resolve=False, private=private)  # names are checked when connecting
    except ValueError as exc:
        raise urllib.error.URLError(str(exc)) from None
    return _openers[private].open(req, timeout=timeout)
