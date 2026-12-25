"""Outbound HTTP guard: http(s) only, never link-local (cloud metadata), optionally never private networks.

Every request the server makes to an admin-supplied URL (forges, webhooks, OIDC, models) goes through `urlopen`, and so does each redirect.
`private` says whether private networks may be reached: False for an address a project admin entered, True for a model address
a global admin or the operator chose, None for the server's --block-private-urls setting (everything else).
"""

from __future__ import annotations

import ipaddress
import socket
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

# shortcut: process-wide switch set once at startup; the address is resolved here and again by urllib, so a DNS answer that
# changes between the two lookups (rebinding) is not caught. Put the server behind an egress firewall for a hard guarantee.
_block_private = False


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
    host = parts.hostname
    try:
        addrs = [host]
        ipaddress.ip_address(host.split("%")[0])
    except ValueError:
        addrs = []
        if resolve:
            try:
                addrs = [i[4][0] for i in socket.getaddrinfo(host, parts.port or 443, proto=socket.IPPROTO_TCP)]
            except OSError:
                pass  # unresolvable: the request itself will fail with a clearer error
    for a in addrs:
        if reason := _bad(a, private):
            raise ValueError(f"{host}: {reason}")


class _Redirects(urllib.request.HTTPRedirectHandler):
    def __init__(self, private: bool | None) -> None:
        self.private = private

    def redirect_request(self, req: Any, fp: Any, code: int, msg: str, headers: Any, newurl: str) -> Any:
        try:
            check(urllib.parse.urljoin(req.full_url, newurl), private=self.private)
        except ValueError as exc:
            raise urllib.error.URLError(f"redirect refused: {exc}") from None
        return super().redirect_request(req, fp, code, msg, headers, newurl)


_openers = {private: urllib.request.build_opener(_Redirects(private)) for private in (None, True, False)}


def urlopen(req: urllib.request.Request | str, timeout: float = 30, *, private: bool | None = None) -> Any:
    url = req if isinstance(req, str) else req.full_url
    try:
        check(url, private=private)
    except ValueError as exc:
        raise urllib.error.URLError(str(exc)) from None
    return _openers[private].open(req, timeout=timeout)
