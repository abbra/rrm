"""Outgoing requests connect only to addresses that were checked."""
from __future__ import annotations

import http.server
import socket
import threading
import urllib.error
from typing import Any, Iterator

import pytest

from rrm import urlguard

NAMES = {"public.test": ["8.8.8.8"], "inside.test": ["127.0.0.1"], "mixed.test": ["8.8.8.8", "10.0.0.5"], "metadata.test": ["169.254.169.254"]}


@pytest.fixture
def lookups(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Names of NAMES asked for. A second lookup of public.test leads inside."""
    asked: list[str] = []
    real = socket.getaddrinfo

    def getaddrinfo(host: str, port: Any, *args: Any, **kw: Any) -> Any:
        if host not in NAMES:
            return real(host, port, *args, **kw)
        asked.append(host)
        addrs = ["127.0.0.1"] if asked.count("public.test") > 1 else NAMES[host]
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (a, port)) for a in addrs]
    monkeypatch.setattr(socket, "getaddrinfo", getaddrinfo)
    return asked


@pytest.fixture
def server() -> Iterator[tuple[int, list[str]]]:
    """A local server that is also a proxy: its port and the requests it got."""
    seen: list[str] = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            seen.append(f"{self.command} {self.path} {self.headers['Host']}")
            if self.path.startswith("/to/"):
                self.send_response(302)
                self.send_header("Location", f"http://{self.path[4:]}/")
            else:
                self.send_response(200 if self.command == "GET" else 403)
            self.send_header("Content-Length", "0")
            self.end_headers()

        do_CONNECT = do_GET

        def log_message(self, *a: Any) -> None:
            pass

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
    yield srv.server_port, seen
    srv.shutdown()
    srv.server_close()


@pytest.mark.parametrize("scheme, port", [("http", 80), ("https", 443)])
def test_the_checked_address_is_the_one_connected_to(lookups: list[str], monkeypatch: pytest.MonkeyPatch, scheme: str, port: int) -> None:
    connected: list[tuple[str, int]] = []

    def create_connection(address: tuple[str, int], *args: Any) -> socket.socket:
        connected.append(address)
        raise ConnectionRefusedError("stop here")
    monkeypatch.setattr(socket, "create_connection", create_connection)
    with pytest.raises(urllib.error.URLError, match="stop here"):
        urlguard.urlopen(f"{scheme}://public.test/", private=False)
    assert connected == [("8.8.8.8", port)] and lookups == ["public.test"]
    for host in ("inside.test", "mixed.test", "metadata.test", "127.0.0.%31"):
        with pytest.raises(urllib.error.URLError, match="blocked|never allowed"):
            urlguard.urlopen(f"{scheme}://{host}/", private=False)
    with pytest.raises(urllib.error.URLError, match="never allowed"):
        urlguard.urlopen(f"{scheme}://metadata.test/", private=True)
    with pytest.raises(urllib.error.URLError):
        urlguard.urlopen(f"{scheme}://{'a' * 70}.test/")
    assert len(connected) == 1


def test_a_request_by_name_and_its_redirects(lookups: list[str], server: tuple[int, list[str]], monkeypatch: pytest.MonkeyPatch) -> None:
    port, seen = server
    monkeypatch.setitem(NAMES, "two.test", ["127.0.0.2", "127.0.0.1"])  # nothing listens on the first
    for host in ("inside.test", "two.test"):
        with urlguard.urlopen(f"http://{host}:{port}/x") as resp:
            assert resp.status == 200
        assert seen.pop() == f"GET /x {host}:{port}"
    with pytest.raises(urllib.error.URLError, match="never allowed"):
        urlguard.urlopen(f"http://inside.test:{port}/to/metadata.test")


def test_a_proxy_may_be_private_but_not_the_target(lookups: list[str], server: tuple[int, list[str]], monkeypatch: pytest.MonkeyPatch) -> None:
    port, seen = server
    for name in ("no_proxy", "NO_PROXY"):
        monkeypatch.delenv(name, raising=False)
    for name in ("http_proxy", "https_proxy"):
        monkeypatch.setenv(name, f"http://127.0.0.1:{port}")
    monkeypatch.setitem(urlguard._openers, False, urlguard._opener(False))
    assert urlguard.urlopen("http://8.8.8.8/x", private=False).status == 200
    with pytest.raises(urllib.error.URLError, match="403"):
        urlguard.urlopen("https://8.8.8.8/x", private=False)
    assert [s.rsplit(" ", 1)[0] for s in seen] == ["GET http://8.8.8.8/x", "CONNECT 8.8.8.8:443"]
    for scheme in ("http", "https"):
        with pytest.raises(urllib.error.URLError, match="blocked"):
            urlguard.urlopen(f"{scheme}://inside.test/", private=False)
    assert len(seen) == 2
