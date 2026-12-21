"""Drive the real UI in headless Chrome over the DevTools protocol (stdlib only); skipped without Chrome."""
from __future__ import annotations

import base64
import json
import os
import shutil
import socket
import struct
import subprocess
import time
import urllib.request
from pathlib import Path

import pytest

from test_web import BAD_DIFF, Harness, make_project, pr_payload, web  # noqa: F401

CHROME = next((p for p in map(shutil.which, ("google-chrome", "chromium", "chromium-browser")) if p), None)
pytestmark = pytest.mark.skipif(CHROME is None, reason="no Chrome/Chromium installed")


class CDP:
    """Just enough of a WebSocket client for DevTools (text frames, no fragmentation from Chrome)."""

    def __init__(self, url: str) -> None:
        host, port = url.split("/")[2].split(":")
        self.sock = socket.create_connection((host, int(port)), timeout=20)
        key = base64.b64encode(os.urandom(16)).decode()
        self.sock.sendall((f"GET /{url.split('/', 3)[3]} HTTP/1.1\r\nHost: {host}:{port}\r\nUpgrade: websocket\r\n"
                           f"Connection: Upgrade\r\nSec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n").encode())
        buf = b""
        while b"\r\n\r\n" not in buf:
            buf += self.sock.recv(1)
        assert b" 101 " in buf.split(b"\r\n")[0]
        self.n, self.events = 0, []

    def _recv(self, n: int) -> bytes:
        out = b""
        while len(out) < n:
            chunk = self.sock.recv(n - len(out))
            if not chunk:
                raise ConnectionError("DevTools closed")
            out += chunk
        return out

    def _frame(self) -> dict:
        _, b = self._recv(2)
        ln = b & 0x7F
        if ln == 126:
            ln = struct.unpack(">H", self._recv(2))[0]
        elif ln == 127:
            ln = struct.unpack(">Q", self._recv(8))[0]
        return json.loads(self._recv(ln))

    def call(self, method: str, **params):
        self.n += 1
        data = json.dumps({"id": self.n, "method": method, "params": params}).encode()
        mask = os.urandom(4)
        hdr = b"\x81" + (bytes([0x80 | len(data)]) if len(data) < 126 else b"\xfe" + struct.pack(">H", len(data)) if len(data) < 65536
                         else b"\xff" + struct.pack(">Q", len(data)))
        self.sock.sendall(hdr + mask + bytes(b ^ mask[i % 4] for i, b in enumerate(data)))
        while True:
            msg = self._frame()
            if msg.get("id") == self.n:
                if "error" in msg:
                    raise RuntimeError(msg["error"])
                return msg.get("result", {})
            self.events.append(msg)

    def eval(self, js: str):
        r = self.call("Runtime.evaluate", expression=js, awaitPromise=True, returnByValue=True)
        if "exceptionDetails" in r:
            raise RuntimeError(r["exceptionDetails"])
        return r["result"].get("value")

    def wait_for(self, js: str, timeout: float = 10.0):
        end = time.time() + timeout
        while time.time() < end:
            v = self.eval(js)
            if v:
                return v
            time.sleep(0.1)
        raise AssertionError(f"timed out waiting for {js}")


@pytest.fixture
def chrome(tmp_path: Path):
    port = socket.socket()
    port.bind(("127.0.0.1", 0))
    dbg = port.getsockname()[1]
    port.close()
    proc = subprocess.Popen([CHROME, "--headless=new", "--no-sandbox", "--disable-gpu", f"--remote-debugging-port={dbg}",
                             f"--user-data-dir={tmp_path / 'chrome'}", "about:blank"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        for _ in range(100):
            try:
                tabs = json.load(urllib.request.urlopen(f"http://127.0.0.1:{dbg}/json"))
                break
            except OSError:
                time.sleep(0.1)
        else:
            pytest.skip("Chrome did not start")
        yield CDP(next(t for t in tabs if t["type"] == "page")["webSocketDebuggerUrl"])
    finally:
        proc.kill()


def test_every_page_renders_without_script_errors(web: Harness, chrome: CDP) -> None:  # noqa: F811
    p = make_project(web)
    web.hook(p, "pull_request", pr_payload(), "d1")
    web.drain()
    item = web.req("GET", "/api/outbox?status=pending")[1]["items"][0]
    web.app.setup_token = ""  # the harness creates its user directly, so there is no first-run setup
    chrome.call("Runtime.enable")
    chrome.call("Log.enable")
    name, value = web.cookie.split("=", 1)
    assert chrome.call("Network.setCookie", name=name, value=value, url=web.base)["success"], web.cookie
    for route in ("dashboard", "queue", "projects", "jobs", "users", "audit", "channels", f"jobs/{item['id']}"):
        chrome.call("Page.navigate", url=f"{web.base}/#/{route}")
        chrome.eval("location.reload()")
        chrome.wait_for("document.querySelector('main h1') !== null && !document.querySelector('main').textContent.includes('Loading…')")
        assert "Error" not in chrome.eval("document.querySelector('main').innerText.slice(0, 200)"), route
    # queue: open the card, the diff section, and use a shortcut
    chrome.call("Page.navigate", url=f"{web.base}/#/queue")
    chrome.eval("location.reload()")
    chrome.wait_for("document.querySelector('article.card') !== null")
    chrome.eval("document.dispatchEvent(new KeyboardEvent('keydown', {key: 'j'}))")
    assert chrome.eval("document.querySelector('article.card.focus') !== null")
    chrome.eval("document.dispatchEvent(new KeyboardEvent('keydown', {key: 'Enter'}))")
    chrome.wait_for("document.querySelector('article.card details summary') !== null")
    chrome.eval("[...document.querySelectorAll('article.card details')].forEach((d) => { d.open = true; })")
    chrome.wait_for("document.body.textContent.includes('first review of this pull request')")
    chrome.wait_for("document.querySelector('pre.diff .add') !== null")
    assert BAD_DIFF.splitlines()[0][:10] in chrome.eval("document.querySelector('pre.diff').textContent")
    bad = [e for e in chrome.events if e.get("method") == "Runtime.exceptionThrown"
           or (e.get("method") == "Log.entryAdded" and e["params"]["entry"]["level"] == "error"
               and not e["params"]["entry"].get("url", "").endswith("/favicon.ico"))]
    assert not bad, bad
