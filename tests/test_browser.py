"""Drive the real UI in headless Chrome over the DevTools protocol (stdlib only); skipped without Chrome."""
from __future__ import annotations

import base64
import json
import os
import secrets
import shutil
import socket
import struct
import subprocess
import time
import urllib.request
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest

from helpers import BAD_DIFF, FakeIdP, Harness, MockForge, login_as, make_project, pr_payload
from rrm.web import accounts, jobs
from rrm.web.policy import DEFAULT_POLICY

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
            try:
                v = self.eval(js)
            except RuntimeError:  # the page is mid-reload, or the element is not there yet
                v = None
            if v:
                return v
            time.sleep(0.1)
        raise AssertionError(f"timed out waiting for {js}")

    def reload(self) -> None:
        """Reload and wait until the old page is gone, so that later waits cannot match it."""
        self.eval("window.beforeReload = true; location.reload()")
        self.wait_for("!window.beforeReload")


def answer(chrome: CDP, label: str) -> None:
    """Press a button in the open in-app dialog and wait until the dialog is gone."""
    chrome.wait_for("document.querySelector('dialog[open]') !== null")
    chrome.eval(f"[...document.querySelectorAll('dialog[open] button')].find(b => b.textContent === {json.dumps(label)}).click()")
    chrome.wait_for("document.querySelector('dialog') === null")


def tab_is(label: str) -> str:
    return f"document.querySelector('main .page-head .tabs a[aria-current=page]')?.textContent === {json.dumps(label)}"


@contextmanager
def launch_chrome(profile: Path) -> Iterator[CDP]:
    port = socket.socket()
    port.bind(("127.0.0.1", 0))
    dbg = port.getsockname()[1]
    port.close()
    proc = subprocess.Popen([CHROME, "--headless=new", "--no-sandbox", "--disable-gpu", f"--remote-debugging-port={dbg}",
                             f"--user-data-dir={profile}", "about:blank"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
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


@pytest.fixture
def chrome(tmp_path: Path) -> Iterator[CDP]:
    with launch_chrome(tmp_path / "chrome") as cdp:
        yield cdp


def test_every_page_renders_without_script_errors(web: Harness, chrome: CDP) -> None:
    p = make_project(web)
    web.hook(p, "pull_request", pr_payload(), "d1")
    web.drain()
    item = web.req("GET", "/api/outbox?status=pending")[1]["items"][0]
    web.app.setup_token = ""  # the harness creates its user directly, so there is no first-run setup
    chrome.call("Runtime.enable")
    chrome.call("Log.enable")
    name, value = web.cookie.split("=", 1)
    assert chrome.call("Network.setCookie", name=name, value=value, url=web.base)["success"], web.cookie
    for route in ("dashboard", "workflow", "queue", "projects", "jobs", "users", "account", "audit", "channels", f"jobs/{item['id']}"):
        chrome.call("Page.navigate", url=f"{web.base}/#/{route}")
        chrome.reload()
        chrome.wait_for("document.querySelector('main h1') !== null && !document.querySelector('main').textContent.includes('Loading…')")
        assert "Error" not in chrome.eval("document.querySelector('main').innerText.slice(0, 200)"), route
    # Open a review from Overview, then follow the evidence and edit its draft.
    chrome.call("Emulation.setDeviceMetricsOverride", width=1280, height=800, deviceScaleFactor=1, mobile=False)
    chrome.call("Page.navigate", url=f"{web.base}/#/dashboard")
    chrome.wait_for("document.querySelector('.attention a.need') !== null")
    chrome.eval("document.querySelector('.attention a.need').click()")
    chrome.wait_for("document.querySelector('.review .finding') !== null")
    assert f"item={item['id']}" in chrome.eval("location.hash")
    chrome.eval("document.dispatchEvent(new KeyboardEvent('keydown', {key: 'Enter'}))")
    chrome.wait_for("document.querySelector('.review textarea') !== null")
    chrome.eval("const draft = document.querySelector('.review textarea'); draft.value = 'Keep this'; draft.dispatchEvent(new Event('input'))")
    chrome.eval("document.querySelector('.review .tabs button:last-child').click()")
    chrome.eval("document.querySelector('.review details').open = true")
    chrome.wait_for("document.body.textContent.includes('first review of this pull request')")
    chrome.eval("document.querySelector('.review .tabs button:first-child').click()")
    chrome.eval("[...document.querySelectorAll('.finding button')].find(b => b.textContent === 'View in diff').click()")
    chrome.wait_for("document.querySelector('pre.diff .add') !== null")
    assert BAD_DIFF.splitlines()[0][:10] in chrome.eval("document.querySelector('pre.diff').textContent")
    chrome.eval("document.dispatchEvent(new KeyboardEvent('keydown', {key: 'x'}))")
    second = web.db.add_outbox(p["id"], None, "issue_triage", "22", body="Other draft", title="Another issue")
    chrome.eval("document.dispatchEvent(new Event('visibilitychange'))")
    chrome.wait_for("document.querySelector('.queue-tools button:not([hidden])') !== null && document.body.innerText.includes('Queue changed')")
    chrome.eval("[...document.querySelectorAll('.queue-tools button')].find(b => b.textContent.includes('Queue changed')).click()")
    chrome.wait_for("document.querySelectorAll('.queue-item').length === 2")
    assert chrome.eval("document.querySelector('.queue-item.current input').checked")
    chrome.eval("document.dispatchEvent(new KeyboardEvent('keydown', {key: 'k'}))")
    chrome.wait_for(f"location.hash.includes('item={second}') && document.querySelector('.review') !== null")
    chrome.eval("document.dispatchEvent(new KeyboardEvent('keydown', {key: 'j'}))")
    chrome.wait_for("document.querySelector('.review .finding') !== null")
    chrome.eval("document.dispatchEvent(new KeyboardEvent('keydown', {key: 'Enter'}))")
    chrome.wait_for("document.querySelector('.review textarea')?.value === 'Keep this'")
    chrome.eval("document.querySelector('.review .save-draft').click()")
    chrome.wait_for("document.querySelector('.review .finding') !== null")
    assert web.req("GET", f"/api/outbox/{item['id']}")[1]["body"] == "Keep this"
    bad = [e for e in chrome.events if e.get("method") == "Runtime.exceptionThrown"
           or (e.get("method") == "Log.entryAdded" and e["params"]["entry"]["level"] == "error"
               and not e["params"]["entry"].get("url", "").endswith("/favicon.ico"))]
    assert not bad, bad


def test_issue_technical_assessment_is_visible_and_not_html(web: Harness, chrome: CDP) -> None:
    p = make_project(web)
    assessment = "Investigate the parser. <script>window.injected = true</script>"
    item = web.db.add_outbox(p["id"], None, "issue_triage", "22", title="Crash",
                             body="Draft", detail={"technical_review": assessment})
    web.app.setup_token = ""
    name, value = web.cookie.split("=", 1)
    chrome.call("Network.setCookie", name=name, value=value, url=web.base)
    chrome.call("Page.navigate", url=f"{web.base}/#/queue?item={item}")
    chrome.wait_for("document.querySelector('.review')?.innerText.includes('Technical assessment')")
    assert assessment in chrome.eval("document.querySelector('.review').innerText")
    assert chrome.eval("window.injected") is None


def test_queue_rereview_enqueues_pr_and_issue_for_project_admins(web: Harness, chrome: CDP) -> None:
    p = make_project(web)
    pr = web.db.add_outbox(p["id"], None, "pr_review", "7", title="Pull request", body="Review")
    issue = web.db.add_outbox(p["id"], None, "issue_triage", "22", title="Issue", body="Triage")
    accounts.create(web.db, "scoped", web.password, "viewer")
    assert web.req("PUT", f"/api/projects/{p['id']}/members", {"username": "scoped", "role": "admin"})[0] == 200
    accounts.create(web.db, "viewer", web.password, "viewer")
    web.app.setup_token = ""
    chrome.call("Runtime.enable")

    def open_item(item: int) -> None:
        chrome.call("Page.navigate", url=f"{web.base}/#/queue?item={item}")
        chrome.reload()
        chrome.wait_for(f"location.hash.includes('item={item}') && document.querySelector('.review') !== null")

    def login_as(user: str) -> None:
        web.cookie = ""
        assert web.req("POST", "/api/login", {"username": user, "password": web.password})[0] == 200
        name, value = web.cookie.split("=", 1)
        chrome.call("Network.setCookie", name=name, value=value, url=web.base)

    button = "[...document.querySelectorAll('.review button')].find(b => b.textContent === 'Re-review')"
    name, value = web.cookie.split("=", 1)
    chrome.call("Network.setCookie", name=name, value=value, url=web.base)
    open_item(pr)
    chrome.wait_for(f"!!{button}")
    chrome.eval(f"{button}.click()")
    chrome.wait_for("document.body.innerText.includes('Review queued; the result will appear as a new item')")
    job = web.db.one("SELECT project_id, kind, ref FROM jobs WHERE kind='review_pr'")
    assert (job["project_id"], job["kind"], job["ref"]) == (p["id"], "review_pr", "7")

    login_as("scoped")
    open_item(issue)
    chrome.wait_for(f"!!{button}")
    chrome.eval(f"{button}.click()")
    chrome.wait_for("document.body.innerText.includes('Review queued; the result will appear as a new item')")
    job = web.db.one("SELECT project_id, kind, ref FROM jobs WHERE kind='triage_issue'")
    assert (job["project_id"], job["kind"], job["ref"]) == (p["id"], "triage_issue", "22")

    login_as("viewer")
    open_item(issue)
    assert not chrome.eval(f"!!{button}")


def test_new_project_wizard_places_issues_and_pull_requests_on_different_forges(web: Harness, chrome: CDP) -> None:
    web.app.setup_token = ""
    chrome.call("Runtime.enable")
    name, value = web.cookie.split("=", 1)
    chrome.call("Network.setCookie", name=name, value=value, url=web.base)
    chrome.call("Page.navigate", url=f"{web.base}/#/projects/new")
    chrome.reload()
    chrome.wait_for("document.querySelector('form.wizard') !== null")
    step = "document.querySelector('.wizard-step:not([hidden])')"
    nxt = "document.querySelector('form.wizard button[type=submit]').click()"

    def set_(sel: str, v: str, ev: str = "input") -> None:
        chrome.eval(f"(() => {{ const e = {step}.querySelector({json.dumps(sel)}); e.value = {json.dumps(v)}; e.dispatchEvent(new Event({json.dumps(ev)}, {{bubbles: true}})); }})()")

    set_("select", "forgejo", "change")
    set_("input[placeholder='git.example.org']", "https://codeberg.org")
    set_("input[placeholder='owner/name or group/project']", "freeipa/freeipa")
    chrome.eval(nxt)
    chrome.wait_for(f"{step}.querySelector('h2').textContent === 'Pull requests'")
    set_("select", "other", "change")  # the first select of this step: where pull requests are
    chrome.wait_for(f"{step}.querySelector(\"input[placeholder='owner/name or group/project']\") !== null && !{step}.querySelector(\"input[placeholder='owner/name or group/project']\").closest('[hidden]')")
    set_("input[placeholder='owner/name or group/project']", "freeipa/freeipa")
    for title in ("What it does", "Model", "Connect"):
        chrome.eval(nxt)
        chrome.wait_for(f"{step}.querySelector('h2').textContent === '{title}'")
    assert chrome.eval(f"{step}.innerText.includes('Issue forge URL')")
    chrome.eval(nxt)
    chrome.wait_for("location.hash.startsWith('#/projects/') && location.hash !== '#/projects/new'")
    made = web.req("GET", "/api/projects")[1]["items"][0]
    p = web.req("GET", f"/api/projects/{made['id']}")[1]
    assert (p["forge"], p["repo"]) == ("github", "freeipa/freeipa")
    assert (p["tracker"]["forge"], p["tracker"]["host"], p["tracker"]["repo"]) == ("forgejo", "https://codeberg.org", "freeipa/freeipa")
    assert p["policy"]["review_prs"] is True


def test_new_project_wizard_reveals_steps_and_creates_the_project(web: Harness, chrome: CDP) -> None:
    web.app.setup_token = ""
    chrome.call("Runtime.enable")
    name, value = web.cookie.split("=", 1)
    chrome.call("Network.setCookie", name=name, value=value, url=web.base)
    chrome.call("Page.navigate", url=f"{web.base}/#/projects/new")
    chrome.reload()
    chrome.wait_for("document.querySelector('form.wizard') !== null")
    step = "document.querySelector('.wizard-step:not([hidden])')"
    visible = lambda sel: f"[...{step}.querySelectorAll({json.dumps(sel)})].some((e) => !e.closest('[hidden]'))"  # noqa: E731
    fill = lambda sel, v: chrome.eval(f"(() => {{ const e = document.querySelector({json.dumps(sel)}); e.value = {json.dumps(v)}; "  # noqa: E731
                                      "e.dispatchEvent(new Event('input', {bubbles: true})); })()")
    assert chrome.eval("document.querySelector('form.wizard button[type=submit]').disabled")  # nothing entered yet
    assert not chrome.eval(visible("input[placeholder='forge access token']"))  # revealed only once a repository is named
    fill("input[placeholder='owner/name or group/project']", "acme/Widgets Core")
    assert chrome.eval(visible("input[placeholder='forge access token']"))
    assert chrome.eval("[...document.querySelectorAll('.wizard-step input')].some((e) => e.value === 'widgets-core')")  # slug from the repo
    chrome.eval("document.querySelector('form.wizard button[type=submit]').click()")
    chrome.wait_for("document.querySelector('.wizard-step:not([hidden]) h2').textContent === 'Pull requests'")
    chrome.eval("document.querySelector('form.wizard button[type=submit]').click()")
    chrome.wait_for("document.querySelector('.wizard-step:not([hidden]) h2').textContent === 'What it does'")
    assert chrome.eval(visible("input[placeholder='ann, bob']"))  # manual: assignment is asked for
    chrome.eval(f"{step}.querySelector('select').value = 'auto'; {step}.querySelector('select').dispatchEvent(new Event('change', {{bubbles: true}}))")
    assert not chrome.eval(visible("input[placeholder='ann, bob']"))  # automatic: assignment is irrelevant
    assert chrome.eval(visible("input[type=number]"))  # but a confidence threshold is asked for
    chrome.eval("document.querySelector('form.wizard button[type=submit]').click()")
    chrome.eval("document.querySelector('form.wizard button[type=submit]').click()")
    chrome.wait_for("document.querySelector('.wizard-step:not([hidden]) h2').textContent === 'Connect'")
    chrome.eval("document.querySelector('form.wizard button[type=submit]').click()")
    chrome.wait_for("location.hash.startsWith('#/projects/') && location.hash !== '#/projects/new'")
    made = next(x for x in web.req("GET", "/api/projects")[1]["items"] if x["slug"] == "widgets-core")
    pol = web.req("GET", f"/api/projects/{made['id']}")[1]["policy"]
    assert made["repo"] == "acme/Widgets Core" and pol["publish"] == {"pr_review": "auto", "issue_triage": "auto"}


def test_new_project_wizard_saves_its_lens_and_price_fields_in_the_policy(web: Harness, chrome: CDP) -> None:
    web.app.setup_token = ""
    chrome.call("Runtime.enable")
    name, value = web.cookie.split("=", 1)
    chrome.call("Network.setCookie", name=name, value=value, url=web.base)
    chrome.call("Page.navigate", url=f"{web.base}/#/projects/new")
    chrome.reload()
    chrome.wait_for("document.querySelector('form.wizard') !== null")
    next_ = lambda: chrome.eval("document.querySelector('form.wizard button[type=submit]').click()")  # noqa: E731
    set_ = lambda sel, v: chrome.eval(f"(() => {{ const e = {sel}; e.value = {json.dumps(v)}; "  # noqa: E731
                                      "e.dispatchEvent(new Event('input', {bubbles: true})); })()")
    by_label = lambda text: ("document.getElementById([...document.querySelectorAll('.wizard-step label')]"  # noqa: E731
                             f".find((l) => l.textContent.trim().startsWith({json.dumps(text)})).htmlFor)")
    set_("document.querySelector(\"input[placeholder='owner/name or group/project']\")", "acme/lensy")
    next_()
    chrome.wait_for("document.querySelector('.wizard-step:not([hidden]) h2').textContent === 'Pull requests'")
    chrome.eval("document.querySelector('form.wizard button[type=submit]').click()")
    chrome.wait_for("document.querySelector('.wizard-step:not([hidden]) h2').textContent === 'What it does'")
    next_()
    chrome.wait_for("document.querySelector('.wizard-step:not([hidden]) h2').textContent === 'Model'")
    set_(by_label("Review lenses"), "security, tests")
    set_(by_label("Lens models"), "security: big-model\ntests: small-model")
    set_(by_label("Merge and summary model"), "small-model")
    set_(by_label("Prices of other models"), "big-model: 10 50\nsmall-model: 0.5 2")
    set_(by_label("Price per million input tokens"), "3")
    next_()
    chrome.wait_for("document.querySelector('.wizard-step:not([hidden]) h2').textContent === 'Connect'")
    next_()
    chrome.wait_for("location.hash.startsWith('#/projects/') && location.hash !== '#/projects/new'")
    made = next(x for x in web.req("GET", "/api/projects")[1]["items"] if x["slug"] == "lensy")
    pol = web.req("GET", f"/api/projects/{made['id']}")[1]["policy"]
    assert pol["lenses"] == ["security", "tests"] and pol["lens_models"] == ["security: big-model", "tests: small-model"]
    assert pol["synthesis_model"] == "small-model" and pol["llm_prices"] == ["big-model: 10 50", "small-model: 0.5 2"] and pol["llm_price_in"] == 3.0
    asked = {"lenses", "lens_models", "synthesis_model", "llm_prices", "llm_price_in"}
    assert {k: v for k, v in pol.items() if k not in asked} == {k: v for k, v in DEFAULT_POLICY.items() if k not in asked}  # as if created through the API


def test_wizard_starts_from_a_preset_and_saves_one(web: Harness, chrome: CDP) -> None:
    web.app.setup_token = ""
    web.db.save_preset({"name": "Careful", "description": "two lenses", "llm": {"provider": "ollama", "model": "llama3:8b", "base_url": "http://gpu:11434"},
                        "policy": {"lenses": ["security", "tests"], "lens_models": ["tests: small"], "llm_prices": ["small: 1 2"], "lens_synthesis": False,
                                   "synthesis_model": "small", "llm_price_in": 3}})
    chrome.call("Runtime.enable")
    name, value = web.cookie.split("=", 1)
    chrome.call("Network.setCookie", name=name, value=value, url=web.base)
    chrome.call("Page.navigate", url=f"{web.base}/#/projects/new")
    chrome.reload()
    chrome.wait_for("document.querySelector('form.wizard') !== null")
    next_ = lambda: chrome.eval("document.querySelector('form.wizard button[type=submit]').click()")  # noqa: E731
    set_ = lambda sel, v: chrome.eval(f"(() => {{ const e = {sel}; e.value = {json.dumps(v)}; "  # noqa: E731
                                      "e.dispatchEvent(new Event('input', {bubbles: true})); e.dispatchEvent(new Event('change', {bubbles: true})); })()")
    set_("document.querySelector(\"input[placeholder='owner/name or group/project']\")", "acme/preset")
    next_()
    chrome.wait_for("document.querySelector('.wizard-step:not([hidden]) h2').textContent === 'Pull requests'")
    chrome.eval("document.querySelector('form.wizard button[type=submit]').click()")
    chrome.wait_for("document.querySelector('.wizard-step:not([hidden]) h2').textContent === 'What it does'")
    next_()
    chrome.wait_for("document.querySelector('.wizard-step:not([hidden]) h2').textContent === 'Model'")
    step = "document.querySelector('.wizard-step:not([hidden])')"
    set_(f"{step}.querySelector('.preset-bar select')", "Careful")
    assert chrome.eval(f"{step}.querySelector('input[placeholder=\\'provider default\\']').value") == "http://gpu:11434"
    assert chrome.eval(f"[...{step}.querySelectorAll('input')].some((e) => e.value === 'llama3:8b')")
    set_(f"{step}.querySelector('.preset-bar input')", "Mine")  # and save the (adjusted) setup under another name
    chrome.eval(f"{step}.querySelector('.preset-bar button').click()")
    chrome.wait_for("document.querySelectorAll('.toast').length > 0")
    next_()
    chrome.wait_for("document.querySelector('.wizard-step:not([hidden]) h2').textContent === 'Connect'")
    next_()
    chrome.wait_for("location.hash.startsWith('#/projects/') && location.hash !== '#/projects/new'")
    made = next(x for x in web.req("GET", "/api/projects")[1]["items"] if x["slug"] == "preset")
    full = web.req("GET", f"/api/projects/{made['id']}")[1]
    assert full["llm"]["provider"] == "ollama" and full["llm"]["model"] == "llama3:8b" and full["llm"]["base_url"] == "http://gpu:11434"
    pol = full["policy"]
    assert pol["lenses"] == ["security", "tests"] and pol["lens_models"] == ["tests: small"] and pol["llm_prices"] == ["small: 1 2"]
    assert pol["lens_synthesis"] is False and pol["synthesis_model"] == "small" and pol["llm_price_in"] == 3.0
    mine = next(p for p in web.db.list_presets() if p["name"] == "Mine")
    assert mine["llm"]["model"] == "llama3:8b" and mine["policy"]["lenses"] == ["security", "tests"] and "api_key" not in mine["llm"]


def test_project_admin_cannot_edit_a_preset_address(web: Harness, chrome: CDP) -> None:
    p = make_project(web)
    web.app.setup_token = ""
    web.db.save_preset({"name": "Internal", "llm": {"provider": "ollama", "model": "m", "base_url": "http://10.0.0.5:11434"}, "policy": {}})
    login_as(web, "lead", "viewer")
    web.db.set_member(p["id"], "lead", "admin")
    chrome.call("Runtime.enable")
    name, value = web.cookie.split("=", 1)
    chrome.call("Network.setCookie", name=name, value=value, url=web.base)
    url = "document.querySelector('form.settings input[placeholder=\\'provider default\\']')"
    pick = lambda sel, v: chrome.eval(f"(() => {{ const e = {sel}; e.value = {json.dumps(v)}; e.dispatchEvent(new Event('change', {{bubbles: true}})); }})()")  # noqa: E731
    chrome.call("Page.navigate", url=f"{web.base}/#/projects/{p['id']}/settings")
    chrome.reload()
    chrome.wait_for(f"{url} !== null")
    assert not chrome.eval(f"{url}.readOnly")
    pick("document.querySelector('.preset-bar select')", "Internal")
    assert chrome.eval(f"{url}.readOnly && {url}.value") == "http://10.0.0.5:11434"
    chrome.eval("document.querySelector('form.settings').requestSubmit()")
    chrome.wait_for("[...document.querySelectorAll('.toast')].some((e) => e.textContent.includes('Project saved'))")
    assert web.db.get_project(p["id"])["llm"]["base_url"] == "http://10.0.0.5:11434"
    chrome.reload()
    chrome.wait_for(f"{url} !== null && {url}.readOnly")  # still locked when opened again
    provider = "[...document.querySelectorAll('form.settings select')].find((s) => [...s.options].some((o) => o.value === 'anthropic'))"
    pick(provider, "anthropic")
    assert chrome.eval(f"!{url}.readOnly && {url}.value === ''")


def test_presets_are_renamed_and_edited_on_the_projects_page(web: Harness, chrome: CDP) -> None:
    web.app.setup_token = ""
    web.db.save_preset({"name": "Careful", "llm": {"provider": "anthropic", "model": "big"}, "policy": {"lenses": ["security"]}})
    chrome.call("Runtime.enable")
    name, value = web.cookie.split("=", 1)
    chrome.call("Network.setCookie", name=name, value=value, url=web.base)
    chrome.call("Page.navigate", url=f"{web.base}/#/projects/presets")
    chrome.reload()
    chrome.wait_for("[...document.querySelectorAll('button')].some((b) => b.textContent === 'Edit')")
    chrome.eval("[...document.querySelectorAll('button')].find((b) => b.textContent === 'Edit').click()")
    chrome.wait_for("document.querySelector('.panel h3') && document.querySelector('.panel h3').textContent === 'Edit preset Careful'")
    set_ = lambda js, v: chrome.eval(f"(() => {{ const e = {js}; e.value = {json.dumps(v)}; e.dispatchEvent(new Event('input', {{bubbles: true}})); }})()")  # noqa: E731
    by_label = lambda text: ("document.getElementById([...document.querySelectorAll('.panel label')]"  # noqa: E731
                             f".find((l) => l.textContent.trim().startsWith({json.dumps(text)})).htmlFor)")
    assert chrome.eval(f"{by_label('Review lenses')}.value") == "security"  # filled from the preset
    set_(by_label("Name"), "Thorough")
    set_(by_label("Model"), "bigger")
    set_(by_label("Review lenses"), "security, tests")
    chrome.eval("[...document.querySelectorAll('button')].find((b) => b.textContent === 'Save preset').click()")
    chrome.wait_for("[...document.querySelectorAll('td, .stack td')].some((t) => t.textContent === 'Thorough')")
    chrome.eval("[...document.querySelectorAll('button')].find((b) => b.textContent === 'New preset').click()")  # and a new one from scratch
    chrome.wait_for("document.querySelector('.panel h3').textContent === 'New preset'")
    set_(by_label("Name"), "Fresh")
    set_(by_label("Model"), "m1")
    chrome.eval("[...document.querySelectorAll('button')].find((b) => b.textContent === 'Save preset').click()")
    chrome.wait_for("[...document.querySelectorAll('td, .stack td')].some((t) => t.textContent === 'Fresh')")
    assert {p["name"]: p["llm"]["model"] for p in web.db.list_presets()}["Fresh"] == "m1"
    only = [p for p in web.db.list_presets() if p["name"] == "Thorough"]
    assert [p["name"] for p in only] == ["Thorough"] and only[0]["llm"]["model"] == "bigger" and only[0]["policy"]["lenses"] == ["security", "tests"]


def test_bugzilla_wizard_has_a_needinfo_step_that_other_forges_skip(web: Harness, chrome: CDP) -> None:
    web.app.setup_token = ""
    chrome.call("Runtime.enable")
    name, value = web.cookie.split("=", 1)
    chrome.call("Network.setCookie", name=name, value=value, url=web.base)
    chrome.call("Page.navigate", url=f"{web.base}/#/projects/new")
    chrome.reload()
    chrome.wait_for("document.querySelector('form.wizard') !== null")
    steps = lambda: chrome.eval("[...document.querySelectorAll('.stepper li')].map((l) => l.innerText).join()")  # noqa: E731
    fill = lambda sel, v: chrome.eval(f"(() => {{ const e = document.querySelector({json.dumps(sel)}); e.value = {json.dumps(v)}; "  # noqa: E731
                                      "e.dispatchEvent(new Event('input', {bubbles: true})); e.dispatchEvent(new Event('change', {bubbles: true})); })()")
    submit = "document.querySelector('form.wizard button[type=submit]').click()"
    assert steps() == "Project,Pull requests,What it does,Model,Connect"
    chrome.eval("(() => { const s = document.querySelector('.wizard-step select'); s.value = 'bugzilla'; s.dispatchEvent(new Event('change', {bubbles: true})); })()")
    assert steps() == "Project,Pull requests,What it does,Needinfo,Model,Connect"
    fill("input[placeholder='Samba 4.1 and newer']", "Fedora")
    assert chrome.eval("document.querySelector('form.wizard button[type=submit]').disabled")
    fill("input[placeholder='https://bugzilla.example.org']", "https://bugzilla.example.org")
    chrome.eval(submit)
    chrome.wait_for("document.querySelector('.wizard-step:not([hidden]) h2').textContent === 'Pull requests'")
    chrome.eval("document.querySelector('form.wizard button[type=submit]').click()")
    chrome.wait_for("document.querySelector('.wizard-step:not([hidden]) h2').textContent === 'What it does'")
    chrome.eval(submit)
    chrome.wait_for("document.querySelector('.wizard-step:not([hidden]) h2').textContent === 'Needinfo'")
    chrome.eval(submit)
    chrome.eval(submit)
    chrome.wait_for("document.querySelector('.wizard-step:not([hidden]) h2').textContent === 'Connect'")
    chrome.eval(submit)
    chrome.wait_for("location.hash.startsWith('#/projects/') && location.hash !== '#/projects/new'")
    made = next(x for x in web.req("GET", "/api/projects")[1]["items"] if x["repo"] == "Fedora")
    pol = web.req("GET", f"/api/projects/{made['id']}")[1]["policy"]
    assert made["forge"] == "bugzilla" and pol["ask_missing_info"] and pol["needinfo_flag"]
    assert not pol["review_prs"] and pol["triage_issues"]
    assert (pol["needinfo_remind_days"], pol["needinfo_close_days"]) == (7, 7)


def test_needinfo_review_opens_its_actionable_followup(web: Harness, chrome: CDP) -> None:
    p = make_project(web)
    followups = []
    for ref, title, verdict, status in (("5", "Crash", "needinfo_reminder", "pending"), ("6", "Freeze", "needinfo_close", "pending"),
                                        ("8", "Slow", "needinfo_reminder", "failed"), ("9", "Hang", "needinfo_close", "failed")):
        request = web.db.add_outbox(p["id"], None, "issue_triage", ref, title=title, body="Details?", detail={"needinfo": "bob@example.org"})
        web.db.x("UPDATE outbox SET status='published', published_at=?, result_json=? WHERE id=?",
                 ("2026-01-01T00:00:00+00:00", json.dumps({"needinfo": True}), request))
        followup = web.db.add_outbox(p["id"], None, "issue_triage", ref, title=title, body="Follow-up",
                                     verdict=verdict, detail={"request": request})
        web.db.x("UPDATE outbox SET status=? WHERE id=?", (status, followup))
        followups.append((title, followup, status))
    waiting = web.db.add_outbox(p["id"], None, "issue_triage", "7", title="Waiting", body="Details?", detail={"needinfo": "bob@example.org"})
    web.db.x("UPDATE outbox SET status='published', published_at=?, result_json=? WHERE id=?",
             ("2026-01-01T00:00:00+00:00", json.dumps({"needinfo": True}), waiting))
    for n in range(30):
        web.db.add_outbox(p["id"], None, "issue_triage", str(100 + n), body="Other")
        failed = web.db.add_outbox(p["id"], None, "issue_triage", str(200 + n), body="Other")
        web.db.x("UPDATE outbox SET status='failed' WHERE id=?", (failed,))
    items = web.req("GET", "/api/needinfo")[1]["items"]
    for title, followup, status in followups:
        item = next(i for i in items if i["title"] == title)
        assert item[f"{status}_followup_id"] == followup
        assert item[f"{'failed' if status == 'pending' else 'pending'}_followup_id"] is None
    waiting_item = next(i for i in items if i["ref"] == "7")
    assert waiting_item["pending_followup_id"] is None and waiting_item["failed_followup_id"] is None
    web.app.setup_token = ""
    chrome.call("Runtime.enable")
    name, value = web.cookie.split("=", 1)
    chrome.call("Network.setCookie", name=name, value=value, url=web.base)
    chrome.call("Page.navigate", url=f"{web.base}/#/needinfo")
    chrome.reload()
    for title, followup, status in followups:
        row = f"[...document.querySelectorAll('main tr')].find(r => r.textContent.includes('{title}'))"
        chrome.wait_for(f"!!{row}?.querySelector('a[href*=\"item=\"]')")
        chrome.eval(f"{row}.querySelector('a[href*=\"item=\"]').click()")
        chrome.wait_for(f"location.hash.includes('item={followup}') && document.querySelector('.queue-item.current')?.dataset.id === '{followup}'")
        assert chrome.eval(f"location.hash.includes('status={status}') && location.hash.includes('offset=25')")
        if status == "failed":
            chrome.wait_for("[...document.querySelectorAll('.review button')].some(b => b.textContent === 'Retry')")
        chrome.eval("location.hash = '#/needinfo'")


def test_needinfo_management_is_separate_and_preserves_filters(web: Harness, chrome: CDP) -> None:
    p = make_project(web)
    oid = web.db.add_outbox(p["id"], None, "issue_triage", "5", title="Crash", body="Please provide details", detail={"needinfo": "bob@example.org"})
    web.db.x("UPDATE outbox SET status='published', published_at=?, result_json=? WHERE id=?",
             ("2026-01-01T00:00:00+00:00", json.dumps({"needinfo": True}), oid))
    web.app.setup_token = ""
    chrome.call("Runtime.enable")
    name, value = web.cookie.split("=", 1)
    chrome.call("Network.setCookie", name=name, value=value, url=web.base)
    chrome.call("Page.navigate", url=f"{web.base}/#/needinfo?stage=waiting")
    chrome.reload()
    chrome.wait_for("document.querySelector('main').innerText.includes('Crash')")
    assert not chrome.eval("document.querySelector('main').innerText.includes('Select all')")
    chrome.eval("[...document.querySelectorAll('main a')].find(a => a.textContent === 'Manage needinfo').click()")
    chrome.wait_for("document.querySelector('main h1')?.textContent === 'Manage needinfo'")
    assert chrome.eval("location.hash.includes('stage=waiting') && location.hash.includes('manage=1')")
    assert chrome.eval("document.querySelectorAll('main details').length") == 3
    assert chrome.eval("document.querySelectorAll('main details[open]').length") == 0
    chrome.eval("(() => { window.previousNeedinfo = document.querySelector('main').firstElementChild; const s = [...document.querySelectorAll('main select')].find(e => [...e.options].some(o => o.value === 'waiting')); s.value = ''; s.dispatchEvent(new Event('change', {bubbles: true})); })()")
    chrome.wait_for("location.hash.includes('manage=1') && !location.hash.includes('stage=waiting') && document.querySelector('main').firstElementChild !== window.previousNeedinfo")
    chrome.eval("document.querySelector('input[aria-label=\"Select all requests that can be acted on\"]').click()")
    assert chrome.eval("document.querySelector('input[aria-label=\"Select #5\"]').checked")
    chrome.eval("document.querySelector('main details').open = true")
    assert chrome.eval("document.querySelector('main details').innerText.includes('Send reminder to selected')")
    chrome.eval("document.querySelectorAll('main details')[2].open = true")
    chrome.eval("[...document.querySelectorAll('main button')].find(b => b.textContent === 'Show audit notes').click()")
    chrome.wait_for("document.querySelector('main').innerText.includes('Audit notes (0)')")
    chrome.eval("[...document.querySelectorAll('main a')].find(a => a.textContent === 'Needinfo').click()")
    chrome.wait_for("document.querySelector('main h1')?.textContent === 'Needinfo'")
    assert not chrome.eval("location.hash.includes('manage=1')")

    accounts.create(web.db, "viewer", web.password, "viewer")
    web.cookie = ""
    assert web.req("POST", "/api/login", {"username": "viewer", "password": web.password})[0] == 200
    name, value = web.cookie.split("=", 1)
    chrome.call("Network.setCookie", name=name, value=value, url=web.base)
    chrome.call("Page.navigate", url=f"{web.base}/#/needinfo?manage=1")
    chrome.reload()
    chrome.wait_for("document.querySelector('main').innerText.includes('Crash')")
    assert not chrome.eval("document.querySelector('main input[type=checkbox]')")
    assert not chrome.eval("document.querySelector('main').innerText.includes('Manage needinfo')")


def test_account_is_separate_from_user_administration(web: Harness, chrome: CDP) -> None:
    web.app.setup_token = ""
    chrome.call("Runtime.enable")
    name, value = web.cookie.split("=", 1)
    chrome.call("Network.setCookie", name=name, value=value, url=web.base)
    chrome.call("Page.navigate", url=f"{web.base}/#/users")
    chrome.reload()
    chrome.wait_for("document.querySelector('main h1')?.textContent === 'Users & teams'")
    assert not chrome.eval("document.querySelector('main').innerText.includes('Change password')")
    chrome.eval("document.querySelector('#account').click()")
    chrome.wait_for("document.querySelector('main h1')?.textContent === 'Account'")
    assert chrome.eval("document.querySelector('main').innerText.includes('Change password')")
    assert chrome.eval("document.querySelector('main').innerText.includes('API tokens')")
    assert not chrome.eval("document.querySelector('main').innerText.includes('Add user')")
    assert chrome.eval("document.querySelector('#account').getAttribute('aria-current')") == "page"

    accounts.create(web.db, "viewer", web.password, "viewer")
    web.cookie = ""
    assert web.req("POST", "/api/login", {"username": "viewer", "password": web.password})[0] == 200
    name, value = web.cookie.split("=", 1)
    chrome.call("Network.setCookie", name=name, value=value, url=web.base)
    chrome.call("Page.navigate", url=f"{web.base}/#/account")
    chrome.reload()
    chrome.wait_for("document.querySelector('main h1')?.textContent === 'Account'")
    assert chrome.eval("document.querySelector('#nav [data-r=users]').hidden")
    assert chrome.eval("document.querySelector('main').innerText.includes('API tokens')")
    chrome.call("Page.navigate", url=f"{web.base}/#/users")
    chrome.wait_for("document.querySelector('main h1')?.textContent === 'Account' && !document.querySelector('main').hasAttribute('aria-busy')")


def test_passkeys_are_ml_dsa_where_supported_and_sign_in(web: Harness, chrome: CDP) -> None:
    from rrm.web import webauthn

    base = web.base.replace("127.0.0.1", "localhost")  # a passkey needs a host name
    web.app.setup_token, web.app.public_url = "", base
    name, value = web.cookie.split("=", 1)
    chrome.call("Network.setCookie", name=name, value=value, url=base)
    chrome.call("Emulation.setFocusEmulationEnabled", enabled=True)
    chrome.call("WebAuthn.enable")
    device = {"protocol": "ctap2", "ctap2Version": "ctap2_1", "transport": "usb", "hasResidentKey": True,
              "hasUserVerification": True, "isUserVerified": True, "automaticPresenceSimulation": True}
    chrome.call("WebAuthn.addVirtualAuthenticator", options=device)
    chrome.call("Page.navigate", url=f"{base}/#/account")
    press = "[...document.querySelectorAll('button')].find((b) => b.textContent === '{}').click()"
    chrome.wait_for("document.querySelector('main')?.innerText.includes('No passkeys yet.')")
    chrome.eval(press.format("Add a passkey"))
    chrome.wait_for("document.querySelector('#toasts').innerText.includes('Passkey added')")
    row = web.db.passkeys(1)[0]
    assert row["alg"] == ("ML-DSA-65" if -49 in webauthn.algorithms() else "ES256")
    chrome.wait_for(f"[...document.querySelectorAll('main td')].some((c) => c.textContent === '{row['alg']}')")
    chrome.eval(press.format("Add a passkey"))
    chrome.wait_for("document.querySelector('#toasts').innerText.includes('already holds a passkey')")
    chrome.call("Network.clearBrowserCookies")
    chrome.reload()
    chrome.wait_for("[...document.querySelectorAll('button')].some((b) => b.textContent === 'Sign in with a passkey')")
    chrome.eval(press.format("Sign in with a passkey"))
    chrome.wait_for("document.querySelector('main h1')?.textContent === 'Account'")
    assert web.db.passkeys(1)[0]["last_used_at"]


def test_project_settings_protect_unsaved_changes(web: Harness, chrome: CDP) -> None:
    p = make_project(web)
    web.app.setup_token = ""
    chrome.call("Runtime.enable")
    name, value = web.cookie.split("=", 1)
    chrome.call("Network.setCookie", name=name, value=value, url=web.base)
    chrome.call("Page.navigate", url=f"{web.base}/#/projects/{p['id']}/settings")
    chrome.reload()
    chrome.wait_for("document.querySelector('form.settings') !== null")
    field = "document.querySelector('form.settings input[type=text]')"
    status = "document.querySelector('.savebar [role=status]').textContent"
    assert chrome.eval(status) == "No unsaved changes"
    original = chrome.eval(f"{field}.value")
    set_name = lambda value: chrome.eval(f"(() => {{ const e = {field}; e.value = {json.dumps(value)}; e.dispatchEvent(new Event('input', {{bubbles: true}})); }})()")  # noqa: E731
    beforeunload = "() => { const e = new Event('beforeunload', {cancelable: true}); dispatchEvent(e); return e.defaultPrevented; }"
    assert not chrome.eval(f"({beforeunload})()")
    set_name("Unsaved")
    assert chrome.eval(status) == "Unsaved changes"
    assert chrome.eval(f"({beforeunload})()")
    chrome.eval("window.prompts = []; window.confirm = m => { window.prompts.push(m); return false; }; window.historyLength = history.length")
    chrome.eval(f"document.querySelector('a[href=\"#/projects/{p['id']}/administration\"]').click()")
    chrome.wait_for("window.prompts.length === 1")
    assert chrome.eval(f"location.hash === '#/projects/{p['id']}/settings' && {field}.value === 'Unsaved'")
    assert chrome.eval("history.length === window.historyLength")
    chrome.eval("document.querySelector('#logout').click()")
    answer(chrome, "Cancel")
    assert chrome.eval(f"{field}.value") == "Unsaved"
    set_name(original)
    assert not chrome.eval(f"({beforeunload})()")
    chrome.eval(f"document.querySelector('a[href=\"#/projects/{p['id']}/administration\"]').click()")
    chrome.wait_for(tab_is("Administration"))
    assert chrome.eval("window.prompts.length") == 1

    chrome.eval(f"location.hash = '#/projects/{p['id']}/settings'")
    chrome.wait_for("document.querySelector('form.settings') !== null")
    set_name("Saved")
    chrome.eval("document.querySelector('form.settings button[type=submit]').click()")
    chrome.wait_for("document.querySelector('main h1')?.textContent === 'Saved'")
    assert web.req("GET", f"/api/projects/{p['id']}")[1]["name"] == "Saved"
    assert not chrome.eval(f"({beforeunload})()")
    set_name("Discarded")
    chrome.eval("history.back()")
    chrome.wait_for(f"window.prompts.length === 2 && location.hash === '#/projects/{p['id']}/settings'")
    assert chrome.eval(f"{field}.value === 'Discarded'")
    chrome.eval("window.confirm = () => true")
    chrome.eval("history.back()")
    chrome.wait_for(tab_is("Administration"))
    assert web.req("GET", f"/api/projects/{p['id']}")[1]["name"] == "Saved"


def test_cancelled_settings_navigation_preserves_forward_history(web: Harness, chrome: CDP) -> None:
    p = make_project(web)
    web.app.setup_token = ""
    chrome.call("Runtime.enable")
    name, value = web.cookie.split("=", 1)
    chrome.call("Network.setCookie", name=name, value=value, url=web.base)
    chrome.call("Page.navigate", url=f"{web.base}/#/projects/{p['id']}/settings")
    chrome.reload()
    chrome.wait_for("document.querySelector('form.settings') !== null")
    if not chrome.eval("Number.isInteger(window.navigation?.currentEntry?.index)"):
        pytest.skip("browser does not expose navigation entry indices")
    chrome.eval(f"document.querySelector('a[href=\"#/projects/{p['id']}/administration\"]').click()")
    chrome.wait_for(tab_is("Administration"))
    chrome.eval("history.back()")
    chrome.wait_for("document.querySelector('form.settings') !== null")
    chrome.eval("(() => { const e = document.querySelector('form.settings input[type=text]'); e.value = 'Unsaved'; e.dispatchEvent(new Event('input', {bubbles: true})); })()")
    chrome.eval("window.prompts = 0; window.confirm = () => { window.prompts++; return false; }")
    chrome.eval("history.forward()")
    chrome.wait_for(f"window.prompts === 1 && location.hash === '#/projects/{p['id']}/settings'")
    assert chrome.eval("document.querySelector('form.settings input[type=text]').value") == "Unsaved"
    chrome.eval("window.confirm = () => true")
    chrome.eval("history.forward()")
    chrome.wait_for(tab_is("Administration"))


def test_users_and_teams_have_separate_views(web: Harness, chrome: CDP) -> None:
    accounts.create(web.db, "viewer", web.password, "viewer")
    web.app.setup_token = ""
    chrome.call("Runtime.enable")
    name, value = web.cookie.split("=", 1)
    chrome.call("Network.setCookie", name=name, value=value, url=web.base)
    chrome.call("Page.navigate", url=f"{web.base}/#/users")
    chrome.reload()
    chrome.wait_for(tab_is("Users"))
    assert chrome.eval("document.querySelector('main').innerText.includes('viewer')")
    assert not chrome.eval("document.querySelector('main').innerText.includes('Add team…')")
    chrome.eval("document.querySelector('main a[href=\"#/users/teams\"]').click()")
    chrome.wait_for(tab_is("Teams"))
    assert chrome.eval("document.querySelector('main').innerText.includes('Add team…')")
    assert not chrome.eval("document.querySelector('main').innerText.includes('Add user…')")
    chrome.eval("document.querySelector('main a[href=\"#/users\"]').click()")
    chrome.wait_for(tab_is("Users"))
    assert chrome.eval("document.querySelector('main').innerText.includes('Add user…')")

    web.cookie = ""
    assert web.req("POST", "/api/login", {"username": "viewer", "password": web.password})[0] == 200
    name, value = web.cookie.split("=", 1)
    chrome.call("Network.setCookie", name=name, value=value, url=web.base)
    chrome.call("Page.navigate", url=f"{web.base}/#/users/teams")
    chrome.reload()
    chrome.wait_for("document.querySelector('main h1')?.textContent === 'Account'")
    assert not chrome.eval("document.querySelector('main').innerText.includes('Add team…')")


def test_add_user_and_channel_wizards(web: Harness, chrome: CDP) -> None:
    web.app.setup_token = ""
    chrome.call("Runtime.enable")
    name, value = web.cookie.split("=", 1)
    chrome.call("Network.setCookie", name=name, value=value, url=web.base)
    step = "document.querySelector('.panel.add .wizard-step:not([hidden])')"
    submit = "document.querySelector('.panel.add button[type=submit]')"

    def open_panel(route: str, label: str) -> None:
        chrome.call("Page.navigate", url=f"{web.base}/#/{route}")
        chrome.reload()
        chrome.wait_for(f"[...document.querySelectorAll('.page-head button')].some((b) => b.textContent.startsWith('{label}'))")
        chrome.eval(f"[...document.querySelectorAll('.page-head button')].find((b) => b.textContent.startsWith('{label}')).click()")
        chrome.wait_for("document.querySelector('.panel.add form.wizard') !== null")

    def set_(sel: str, v: str, ev: str = "input") -> None:
        chrome.eval(f"(() => {{ const e = document.querySelector({json.dumps(sel)}); e.value = {json.dumps(v)}; e.dispatchEvent(new Event({json.dumps(ev)}, {{bubbles: true}})); }})()")

    # user: the password field appears once there is a username; two steps; created with the chosen role
    open_panel("users", "Add user")
    assert chrome.eval(f"{step}.innerText.includes('Password')") is False
    set_(".panel.add input[type=text]", "newbie")
    assert chrome.eval(f"{step}.innerText.includes('Password') && {submit}.disabled")
    set_(".panel.add input[type=password]", secrets.token_urlsafe(24))
    chrome.eval(f"{submit}.click()")
    chrome.wait_for(f"{step}.querySelector('h2').textContent === 'Access'")
    assert chrome.eval("document.querySelector('.panel.add select').value") == "member"
    set_(".panel.add select", "approver", "change")
    assert chrome.eval(f"{step}.innerText.includes('approve, drop')")
    chrome.eval(f"{submit}.click()")
    chrome.wait_for("document.body.innerText.includes('newbie')")
    assert [u["role"] for u in web.req("GET", "/api/users")[1]["items"] if u["username"] == "newbie"] == ["approver"]

    # channel: the secret is asked for only by kinds that sign or authenticate
    open_panel("channels/manage", "Add channel")
    chrome.eval(f"{submit}.click()")  # slack
    assert chrome.eval(f"!{step}.innerText.includes('Signing secret')")
    chrome.eval("document.querySelector('.panel.add .stepper a').click()")
    set_(".panel.add select", "webhook", "change")
    chrome.eval(f"{submit}.click()")
    assert chrome.eval(f"{step}.innerText.includes('Signing secret')")
    set_("#ch-target", "https://example.org/hook")
    assert chrome.eval(f"{submit}.disabled")  # secret too short
    set_("#ch-secret", secrets.token_urlsafe(24))
    chrome.eval(f"{submit}.click()")
    chrome.wait_for(f"{step}.querySelector('h2').textContent === 'When'")
    chrome.eval(f"{submit}.click()")
    chrome.wait_for("document.querySelector('form.wizard') === null && document.querySelector('main').innerText.includes('webhook')")
    ch = web.req("GET", "/api/channels")[1]["items"]
    assert [(c["kind"], c["events"]) for c in ch] == [("webhook", ["outbox_pending"])]


def test_notification_channels_separate_status_and_management(web: Harness, chrome: CDP) -> None:
    status, channel = web.req("POST", "/api/channels", {"name": "ops", "kind": "slack", "target": "https://example.invalid/h", "events": ["job_failed"]})
    assert status == 200
    accounts.create(web.db, "viewer", web.password, "viewer")
    web.app.setup_token = ""
    chrome.call("Runtime.enable")
    name, value = web.cookie.split("=", 1)
    chrome.call("Network.setCookie", name=name, value=value, url=web.base)
    chrome.call("Page.navigate", url=f"{web.base}/#/channels")
    chrome.reload()
    chrome.wait_for("document.querySelector('main').innerText.includes('ops')")
    assert not chrome.eval("[...document.querySelectorAll('main button')].some(b => ['Test', 'Delete', 'Add channel…'].includes(b.textContent))")
    chrome.eval("document.querySelector('main a[href=\"#/channels/manage\"]').click()")
    chrome.wait_for("document.querySelector('main h1')?.textContent === 'Manage notification channels'")
    assert chrome.eval("[...document.querySelectorAll('main button')].some(b => b.textContent === 'Test')")
    assert chrome.eval("[...document.querySelectorAll('main button')].some(b => b.textContent === 'Add channel…')")
    chrome.eval("[...document.querySelectorAll('main button')].find(b => b.textContent === 'Delete').click()")
    answer(chrome, "Cancel")
    assert web.req("GET", "/api/channels")[1]["items"][0]["id"] == channel["id"]
    chrome.eval("[...document.querySelectorAll('main button')].find(b => b.textContent === 'Delete').click()")
    answer(chrome, "Delete channel")
    chrome.wait_for("document.querySelector('main').innerText.includes('No channels yet.')")
    assert web.req("GET", "/api/channels")[1]["items"] == []
    chrome.eval("document.querySelector('main a[href=\"#/channels\"]').click()")
    chrome.wait_for("document.querySelector('main h1')?.textContent === 'Notifications'")
    assert not chrome.eval("document.querySelector('.panel.add')")

    web.cookie = ""
    assert web.req("POST", "/api/login", {"username": "viewer", "password": web.password})[0] == 200
    name, value = web.cookie.split("=", 1)
    chrome.call("Network.setCookie", name=name, value=value, url=web.base)
    chrome.call("Page.navigate", url=f"{web.base}/#/channels/manage")
    chrome.reload()
    chrome.wait_for("document.querySelector('main').innerText.includes('Failed to load:')")
    assert not chrome.eval("document.querySelector('.panel.add')")


def test_project_list_separates_browsing_from_management(web: Harness, chrome: CDP) -> None:
    p = make_project(web)
    web.app.setup_token = ""
    chrome.call("Runtime.enable")
    name, value = web.cookie.split("=", 1)
    chrome.call("Network.setCookie", name=name, value=value, url=web.base)
    chrome.call("Page.navigate", url=f"{web.base}/#/projects")
    chrome.reload()
    chrome.wait_for("document.querySelector('main a[href=\"#/projects/manage\"]') !== null")
    assert chrome.eval(f"document.querySelector('main a[href=\"#/projects/{p['id']}\"]') !== null")
    assert not chrome.eval("document.querySelector('main').innerText.includes('Import project')")
    chrome.eval("document.querySelector('main a[href=\"#/projects/manage\"]').click()")
    chrome.wait_for("document.querySelector('main h1')?.textContent === 'Manage projects'")
    assert chrome.eval("document.querySelector('main').innerText.includes('Import project')")
    assert chrome.eval("document.querySelector('main a[href=\"#/projects/new\"]') !== null")
    assert chrome.eval("document.querySelector('main a[href=\"#/projects/presets\"]') !== null")
    assert chrome.eval(f"document.querySelector('main a[href=\"#/projects/{p['id']}/settings\"]') !== null")

    accounts.create(web.db, "viewer", web.password, "viewer")
    web.cookie = ""
    assert web.req("POST", "/api/login", {"username": "viewer", "password": web.password})[0] == 200
    name, value = web.cookie.split("=", 1)
    chrome.call("Network.setCookie", name=name, value=value, url=web.base)
    chrome.call("Page.navigate", url=f"{web.base}/#/projects")
    chrome.reload()
    chrome.wait_for(f"document.querySelector('main a[href=\"#/projects/{p['id']}\"]') !== null")
    assert not chrome.eval("document.querySelector('main a[href=\"#/projects/manage\"]')")


def test_project_controls_follow_project_roles(web: Harness, chrome: CDP) -> None:
    p = make_project(web)
    other = web.req("POST", "/api/projects", {"slug": "other", "name": "Other", "forge": "github", "repo": "acme/other"})[1]
    accounts.create(web.db, "scoped", web.password, "viewer")
    assert web.req("PUT", f"/api/projects/{p['id']}/members", {"username": "scoped", "role": "admin"})[0] == 200
    web.app.setup_token = ""
    web.cookie = ""
    assert web.req("POST", "/api/login", {"username": "scoped", "password": web.password})[0] == 200
    chrome.call("Runtime.enable")
    name, value = web.cookie.split("=", 1)
    chrome.call("Network.setCookie", name=name, value=value, url=web.base)

    def visit(path: str, ready: str) -> None:
        chrome.call("Page.navigate", url=f"{web.base}/#/{path}")
        chrome.reload()
        chrome.wait_for(ready)

    visit(f"projects/{other['id']}", "document.querySelector('main h1')?.textContent === 'Other'")
    assert not chrome.eval("document.querySelector('main a[href$=\"/settings\"]')")
    assert not chrome.eval("document.querySelector('main').innerText.includes('Look for new work')")
    visit(f"projects/{other['id']}/settings", "document.querySelector('main').innerText.includes('You do not have permission')")
    assert not chrome.eval("document.querySelector('form.settings')")
    assert not chrome.eval("document.querySelector('main .page-head .tabs')")

    visit(f"projects/{p['id']}", "document.querySelector('main a[href$=\"/settings\"]') !== null")
    assert chrome.eval("document.querySelector('main').innerText.includes('Look for new work')")
    chrome.eval("document.querySelector('main a[href$=\"/settings\"]').click()")
    chrome.wait_for("document.querySelector('form.settings') !== null")
    chrome.eval("document.querySelector('main a[href$=\"/administration\"]').click()")
    chrome.wait_for("document.querySelector('main').innerText.includes('Redeliver ALL webhooks')")
    assert not chrome.eval("document.querySelector('main').innerText.includes('Delete project')")
    assert not chrome.eval("document.querySelector('main').innerText.includes('Import settings')")
    assert chrome.eval("document.querySelector('main').innerText.includes('Project roles')")


def test_project_use_and_settings_are_separate(web: Harness, chrome: CDP) -> None:
    p = make_project(web)
    web.app.setup_token = ""
    chrome.call("Runtime.enable")
    name, value = web.cookie.split("=", 1)
    chrome.call("Network.setCookie", name=name, value=value, url=web.base)
    chrome.call("Page.navigate", url=f"{web.base}/#/projects/{p['id']}")
    chrome.reload()
    chrome.wait_for("document.querySelector('main a[href$=\"/settings\"]') !== null")
    assert chrome.eval("document.querySelector('main').innerText.includes('Look for new work')")
    assert not chrome.eval("document.querySelector('main').innerText.includes('Delete project')")
    chrome.eval("document.querySelector('main a[href$=\"/settings\"]').click()")
    chrome.wait_for("document.querySelector('form.settings') !== null")
    assert not chrome.eval("document.querySelector('main').innerText.includes('Delete project')")
    assert not chrome.eval("document.querySelector('main').innerText.includes('Look for new work')")
    chrome.eval("document.querySelector('main a[href$=\"/administration\"]').click()")
    chrome.wait_for("document.querySelector('main').innerText.includes('Redeliver ALL webhooks')")
    assert chrome.eval("document.querySelector('main').innerText.includes('Delete project')")
    assert not chrome.eval("document.querySelector('form.settings')")
    assert not chrome.eval("document.querySelector('main').innerText.includes('Look for new work')")
    chrome.eval(f"document.querySelector('main a[href=\"#/projects/{p['id']}\"]').click()")
    chrome.wait_for("document.querySelector('main').innerText.includes('Look for new work')")


def test_deleting_a_project_needs_its_name(web: Harness, chrome: CDP) -> None:
    p = make_project(web)
    web.app.setup_token = ""
    name, value = web.cookie.split("=", 1)
    chrome.call("Network.setCookie", name=name, value=value, url=web.base)
    chrome.call("Page.navigate", url=f"{web.base}/#/projects/{p['id']}/administration")
    chrome.reload()
    button = "[...document.querySelectorAll('.danger-zone button')].find(b => b.textContent === 'Delete project')"
    chrome.wait_for(f"!!{button}")
    chrome.eval(f"(() => {{ const b = {button}; b.focus(); b.click(); }})()")
    chrome.wait_for("document.querySelector('dialog[open]') !== null")
    type_ = lambda v: chrome.eval(f"(() => {{ const e = document.querySelector('dialog input'); e.value = {json.dumps(v)}; e.dispatchEvent(new Event('input', {{bubbles: true}})); }})()")  # noqa: E731
    disabled = "document.querySelector('dialog button[type=submit]').disabled"
    assert chrome.eval(disabled) and chrome.eval("document.activeElement === document.querySelector('dialog input')")
    type_("wrong")
    assert chrome.eval(disabled)
    for kind in ("keyDown", "keyUp"):
        chrome.call("Input.dispatchKeyEvent", type=kind, key="Escape", code="Escape", windowsVirtualKeyCode=27)
    chrome.wait_for("document.querySelector('dialog') === null")
    chrome.wait_for(f"document.activeElement === {button}")
    assert web.req("GET", f"/api/projects/{p['id']}")[0] == 200
    chrome.eval(f"{button}.click()")
    chrome.wait_for("document.querySelector('dialog[open]') !== null")
    type_(p["slug"])
    assert not chrome.eval(disabled)
    answer(chrome, "Delete project")
    chrome.wait_for("location.hash === '#/projects'")
    assert web.req("GET", f"/api/projects/{p['id']}")[0] == 404


def test_team_and_project_edit_wizards(web: Harness, chrome: CDP) -> None:
    p = make_project(web)
    web.app.setup_token = ""
    chrome.call("Runtime.enable")
    name, value = web.cookie.split("=", 1)
    chrome.call("Network.setCookie", name=name, value=value, url=web.base)
    step = "document.querySelector('.wizard-step:not([hidden])')"
    submit = "[...document.querySelectorAll('form.wizard button[type=submit]')].pop()"

    def go(route: str, ready: str) -> None:
        chrome.call("Page.navigate", url=f"{web.base}/#/{route}")
        chrome.reload()
        chrome.wait_for(ready)

    def set_(sel: str, v: str, ev: str = "input") -> None:
        chrome.eval(f"(() => {{ const e = document.querySelector({json.dumps(sel)}); e.value = {json.dumps(v)}; e.dispatchEvent(new Event({json.dumps(ev)}, {{bubbles: true}})); }})()")

    # team: quota fields appear only when limits are asked for; ticked members are added with their role
    go("users/teams", "[...document.querySelectorAll('.page-head button')].some((b) => b.textContent.startsWith('Add team'))")
    chrome.eval("[...document.querySelectorAll('.page-head button')].find((b) => b.textContent.startsWith('Add team')).click()")
    chrome.wait_for("document.querySelector('.panel.add form.wizard') !== null")
    set_(".panel.add input[type=text]", "QA")
    assert chrome.eval(f"!{step}.innerText.includes('Project quota')")
    chrome.eval("document.getElementById([...document.querySelectorAll('.panel.add label')].find((l) => l.textContent.includes('Set limits')).htmlFor).click()")
    assert chrome.eval(f"{step}.innerText.includes('Project quota')")
    set_(".panel.add input[type=number]", "3")
    chrome.eval(f"{submit}.click()")
    chrome.wait_for(f"{step}.querySelector('h2').textContent === 'Members'")
    chrome.eval("document.getElementById([...document.querySelectorAll('.panel.add label')].find((l) => l.textContent.includes('admin')).htmlFor).click()")
    chrome.eval(f"{submit}.click()")
    chrome.wait_for("document.body.innerText.includes('admin (approver)')")
    team = web.req("GET", "/api/teams")[1]["items"][0]
    assert (team["name"], team["max_projects"], team["members"]) == ("QA", 3, [{"username": "admin", "role": "approver"}])

    # existing team: untick the member, tick nobody else; only the difference is sent
    chrome.eval("[...document.querySelectorAll('button')].find((b) => b.textContent.startsWith('Members')).click()")
    chrome.wait_for("document.querySelector('form.nested') !== null")
    chrome.eval("document.getElementById(document.querySelector('form.nested label').htmlFor).click()")
    chrome.eval("document.querySelector('form.nested button[type=submit]').click()")
    chrome.wait_for("!document.body.innerText.includes('admin (approver)')")
    assert web.req("GET", "/api/teams")[1]["items"][0]["members"] == []

    # project edit: every section is reachable at once, nothing else changes when one field is saved
    before = web.req("GET", f"/api/projects/{p['id']}")[1]
    go(f"projects/{p['id']}/settings", "document.querySelector('form.settings') !== null")
    assert chrome.eval("[...document.querySelectorAll('.sections li:not([hidden])')].map((l) => l.innerText).join()") == "Project,Pull requests,Behaviour,Model,Webhook"
    set_("form.settings input[type=text]", "Renamed")
    chrome.eval("document.querySelector('form.settings button[type=submit]').click()")
    chrome.wait_for("document.querySelector('main h1').textContent === 'Renamed'")
    after = web.req("GET", f"/api/projects/{p['id']}")[1]
    assert after["name"] == "Renamed" and {**after, "name": ""} == {**before, "name": ""}


def test_overview_analytics_links_match_job_and_published_counts(web: Harness, chrome: CDP) -> None:
    p = make_project(web)
    queued = jobs.enqueue(web.db, p["id"], "review_pr", "queued")
    running = jobs.enqueue(web.db, p["id"], "review_pr", "running")
    failed = jobs.enqueue(web.db, p["id"], "review_pr", "failed")
    web.db.x("UPDATE jobs SET status='running' WHERE id=?", (running,))
    web.db.x("UPDATE jobs SET status='failed' WHERE id=?", (failed,))
    published = web.db.add_outbox(p["id"], None, "issue_triage", "1", body="", title="Recent")
    fallback = web.db.add_outbox(p["id"], None, "issue_triage", "2", body="", title="Fallback")
    old = web.db.add_outbox(p["id"], None, "issue_triage", "3", body="", title="Old")
    recent_date = time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime(time.time() - 6 * 86400))
    old_date = time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime(time.time() - 8 * 86400))
    web.db.x("UPDATE outbox SET status='published', published_at=? WHERE id=?", (recent_date, published))
    web.db.x("UPDATE outbox SET status='published', published_at='', decided_at=? WHERE id=?", (recent_date, fallback))
    web.db.x("UPDATE outbox SET status='published', published_at=? WHERE id=?", (old_date, old))
    dashboard = web.req("GET", "/api/dashboard")[1]
    assert dashboard["jobs_queued"] == 2 and dashboard["published_7d"] == 2
    web.app.setup_token = ""
    chrome.call("Runtime.enable")
    name, value = web.cookie.split("=", 1)
    chrome.call("Network.setCookie", name=name, value=value, url=web.base)
    chrome.call("Page.navigate", url=f"{web.base}/#/dashboard")
    chrome.reload()
    chrome.wait_for("document.querySelector('.analytics') !== null")
    chrome.eval("document.querySelector('.analytics').open = true")
    chrome.wait_for("document.querySelector('.analytics a[href=\"#/jobs?status=active\"]') !== null")
    assert chrome.eval("document.querySelector('.analytics a[href=\"#/jobs?status=active\"] .num').textContent") == "2"
    assert chrome.eval("document.querySelector('.analytics a[href=\"#/queue?status=published&recent=7d\"] .num').textContent") == "2"
    chrome.eval("document.querySelector('.analytics a[href=\"#/jobs?status=active\"]').click()")
    chrome.wait_for(f"document.querySelector('a[href=\"#/job/{running}\"]') !== null")
    assert chrome.eval(f"document.querySelector('a[href=\"#/job/{queued}\"]') !== null")
    assert not chrome.eval(f"document.querySelector('a[href=\"#/job/{failed}\"]')")
    chrome.eval("location.hash = '#/dashboard'")
    chrome.wait_for("document.querySelector('.analytics') !== null")
    chrome.eval("document.querySelector('.analytics').open = true")
    chrome.wait_for("document.querySelector('.analytics a[href=\"#/queue?status=published&recent=7d\"]') !== null")
    chrome.eval("document.querySelector('.analytics a[href=\"#/queue?status=published&recent=7d\"]').click()")
    chrome.wait_for(f"document.querySelector('.queue-item[data-id=\"{published}\"]') !== null")
    assert chrome.eval(f"document.querySelector('.queue-item[data-id=\"{fallback}\"]') !== null")
    assert not chrome.eval(f"document.querySelector('.queue-item[data-id=\"{old}\"]')")


def test_workflow_recent_links_match_project_and_time_counts(web: Harness, chrome: CDP) -> None:
    p = make_project(web)
    other = web.req("POST", "/api/projects", {"slug": "other", "name": "Other", "forge": "github", "repo": "acme/other"})[1]
    published = web.db.add_outbox(p["id"], None, "issue_triage", "1", body="", title="Recent published")
    fallback = web.db.add_outbox(p["id"], None, "issue_triage", "2", body="", title="Decision fallback")
    old_published = web.db.add_outbox(p["id"], None, "issue_triage", "3", body="", title="Old published")
    dropped = web.db.add_outbox(p["id"], None, "issue_triage", "4", body="", title="Recent dropped")
    old_dropped = web.db.add_outbox(p["id"], None, "issue_triage", "5", body="", title="Old dropped")
    foreign = web.db.add_outbox(other["id"], None, "issue_triage", "6", body="", title="Foreign published")
    recent = time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(time.time() - 6 * 86400))
    old = time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(time.time() - 8 * 86400))
    web.db.x("UPDATE outbox SET status='published', published_at=? WHERE id IN (?, ?)", (recent, published, foreign))
    web.db.x("UPDATE outbox SET status='published', published_at='', decided_at=? WHERE id=?", (recent, fallback))
    web.db.x("UPDATE outbox SET status='published', published_at=?, decided_at=? WHERE id=?", (old, recent, old_published))
    web.db.x("UPDATE outbox SET status='dropped', decided_at=? WHERE id=?", (recent, dropped))
    web.db.x("UPDATE outbox SET status='dropped', decided_at=? WHERE id=?", (old, old_dropped))
    result = web.req("GET", f"/api/outbox?status=published&project_id={p['id']}&recent=7d&counts=1")[1]
    assert {r["id"] for r in result["items"]} == {published, fallback}
    assert result["counts"]["total"] == 3
    assert [r["id"] for r in web.req("GET", f"/api/outbox?status=published&project_id={p['id']}&recent=7d&q=Decision")[1]["items"]] == [fallback]
    assert web.req("GET", "/api/outbox?recent=other")[0] == 400
    assert web.req("POST", "/api/me/filters", {"name": "recent", "filter": {"recent": "7d"}})[1]["items"][0]["filter"]["recent"] == "7d"
    web.app.setup_token = ""
    chrome.call("Runtime.enable")
    name, value = web.cookie.split("=", 1)
    chrome.call("Network.setCookie", name=name, value=value, url=web.base)
    chrome.call("Page.navigate", url=f"{web.base}/#/workflow")
    chrome.reload()
    section = f"document.querySelector('a[href=\"#/projects/{p['id']}\"]').closest('section')"
    chrome.wait_for(f"{section}?.querySelector('.s-done') !== null")
    assert chrome.eval(f"{section}.querySelector('.s-done .num').textContent") == "2"
    assert chrome.eval(f"{section}.querySelector('.side a').textContent").startswith("1 dropped")
    chrome.eval(f"{section}.querySelector('.s-done').click()")
    chrome.wait_for(f"document.querySelector('.queue-item[data-id=\"{published}\"]') !== null")
    assert chrome.eval(f"document.querySelector('.queue-item[data-id=\"{fallback}\"]') !== null")
    assert not chrome.eval(f"document.querySelector('.queue-item[data-id=\"{old_published}\"]')")
    assert not chrome.eval(f"document.querySelector('.queue-item[data-id=\"{foreign}\"]')")
    assert chrome.eval("[...document.querySelectorAll('.queue-tools details select')].some(s => s.value === '7d')")
    chrome.eval("location.hash = '#/workflow'")
    chrome.wait_for(f"{section}?.querySelector('.side a') !== null")
    chrome.eval(f"{section}.querySelector('.side a').click()")
    chrome.wait_for(f"document.querySelector('.queue-item[data-id=\"{dropped}\"]') !== null")
    assert not chrome.eval(f"document.querySelector('.queue-item[data-id=\"{old_dropped}\"]')")
    chrome.eval("const s = [...document.querySelectorAll('.queue-tools details select')].find(x => x.value === '7d'); s.value = ''; s.dispatchEvent(new Event('change', {bubbles: true}))")
    chrome.wait_for(f"document.querySelector('.queue-item[data-id=\"{old_dropped}\"]') !== null")
    chrome.eval("(() => { const s = [...document.querySelectorAll('.queue-tools details select')].find(x => [...x.options].some(o => o.textContent === 'recent')); s.value = [...s.options].find(o => o.textContent === 'recent').value; s.dispatchEvent(new Event('change', {bubbles: true})); })()")
    chrome.wait_for("location.hash.includes('recent=7d') && [...document.querySelectorAll('.queue-tools details select')].some(s => s.value === '7d')")


def test_workflow_publishing_link_matches_project_and_status_count(web: Harness, chrome: CDP) -> None:
    p = make_project(web)
    other = web.req("POST", "/api/projects", {"slug": "other", "name": "Other", "forge": "github", "repo": "acme/other"})[1]
    approved = web.db.add_outbox(p["id"], None, "issue_triage", "1", body="", title="Approved")
    publishing = web.db.add_outbox(p["id"], None, "issue_triage", "2", body="", title="Publishing")
    pending = web.db.add_outbox(p["id"], None, "issue_triage", "3", body="", title="Pending")
    foreign = web.db.add_outbox(other["id"], None, "issue_triage", "4", body="", title="Foreign")
    web.db.x("UPDATE outbox SET status='approved' WHERE id IN (?, ?)", (approved, foreign))
    web.db.x("UPDATE outbox SET status='publishing' WHERE id=?", (publishing,))
    results = web.req("GET", f"/api/outbox?status=in_flight&project_id={p['id']}&q=Publish")[1]["items"]
    assert [r["id"] for r in results] == [publishing]
    assert web.req("GET", "/api/outbox?status=invalid")[0] == 400
    web.app.setup_token = ""
    chrome.call("Runtime.enable")
    name, value = web.cookie.split("=", 1)
    chrome.call("Network.setCookie", name=name, value=value, url=web.base)
    chrome.call("Page.navigate", url=f"{web.base}/#/workflow")
    chrome.reload()
    section = f"document.querySelector('a[href=\"#/projects/{p['id']}\"]').closest('section')"
    chrome.wait_for(f"{section}?.querySelector('.s-publish') !== null")
    assert chrome.eval(f"{section}.querySelector('.s-publish .num').textContent") == "2"
    chrome.eval(f"{section}.querySelector('.s-publish').click()")
    chrome.wait_for(f"document.querySelector('.queue-item[data-id=\"{publishing}\"]') !== null")
    assert chrome.eval(f"document.querySelector('.queue-item[data-id=\"{approved}\"]') !== null")
    assert not chrome.eval(f"document.querySelector('.queue-item[data-id=\"{pending}\"]')")
    assert not chrome.eval(f"document.querySelector('.queue-item[data-id=\"{foreign}\"]')")
    assert chrome.eval("document.querySelector('.queue-tools details select').value") == "in_flight"


def test_workflow_job_links_match_project_and_status_counts(web: Harness, chrome: CDP) -> None:
    p = make_project(web)
    other = web.req("POST", "/api/projects", {"slug": "other", "name": "Other", "forge": "github", "repo": "acme/other"})[1]
    queued = jobs.enqueue(web.db, p["id"], "review_pr", "alpha")
    running = jobs.enqueue(web.db, p["id"], "review_pr", "beta")
    failed = jobs.enqueue(web.db, p["id"], "review_pr", "gamma")
    foreign = jobs.enqueue(web.db, other["id"], "review_pr", "foreign")
    foreign_failed = jobs.enqueue(web.db, other["id"], "review_pr", "foreign-failed")
    web.db.x("UPDATE jobs SET status='running' WHERE id=?", (running,))
    web.db.x("UPDATE jobs SET status='failed' WHERE id IN (?, ?)", (failed, foreign_failed))
    assert [j["id"] for j in web.req("GET", f"/api/jobs?status=active&project_id={p['id']}&q=alpha")[1]["items"]] == [queued]
    web.app.setup_token = ""
    chrome.call("Runtime.enable")
    name, value = web.cookie.split("=", 1)
    chrome.call("Network.setCookie", name=name, value=value, url=web.base)
    chrome.call("Page.navigate", url=f"{web.base}/#/workflow")
    chrome.reload()
    section = f"document.querySelector('a[href=\"#/projects/{p['id']}\"]').closest('section')"
    chrome.wait_for(f"{section}?.querySelector('.s-analysing') !== null")
    assert chrome.eval(f"{section}.querySelector('.s-analysing .num').textContent") == "2"
    chrome.eval(f"{section}.querySelector('.s-analysing').click()")
    chrome.wait_for(f"document.querySelector('a[href=\"#/job/{running}\"]') !== null")
    assert chrome.eval(f"document.querySelector('a[href=\"#/job/{queued}\"]') !== null")
    assert not chrome.eval(f"document.querySelector('a[href=\"#/job/{failed}\"]')")
    assert not chrome.eval(f"document.querySelector('a[href=\"#/job/{foreign}\"]')")
    assert chrome.eval("document.querySelector('main select').value") == "active"
    chrome.eval("location.hash = '#/workflow'")
    chrome.wait_for(f"{section}?.querySelector('.side a.bad') !== null")
    chrome.eval(f"{section}.querySelector('.side a.bad').click()")
    chrome.wait_for(f"document.querySelector('a[href=\"#/job/{failed}\"]') !== null")
    assert not chrome.eval(f"document.querySelector('a[href=\"#/job/{queued}\"]')")
    assert not chrome.eval(f"document.querySelector('a[href=\"#/job/{foreign_failed}\"]')")


def test_jobs_management_is_separate_and_project_scoped(web: Harness, chrome: CDP) -> None:
    p = make_project(web)
    other = web.req("POST", "/api/projects", {"slug": "other", "name": "Other", "forge": "github", "repo": "acme/other"})[1]
    job = jobs.enqueue(web.db, p["id"], "review_pr", "1")
    other_job = jobs.enqueue(web.db, other["id"], "review_pr", "2")
    delivery = web.db.log_delivery(p["id"], "d1", "pull_request", "queued", 200, "", "", 2, payload=b"{}")
    other_delivery = web.db.log_delivery(other["id"], "d2", "pull_request", "queued", 200, "", "", 2, payload=b"{}")
    accounts.create(web.db, "scoped", web.password, "viewer")
    assert web.req("PUT", f"/api/projects/{p['id']}/members", {"username": "scoped", "role": "admin"})[0] == 200
    accounts.create(web.db, "viewer", web.password, "viewer")
    web.app.setup_token = ""
    chrome.call("Runtime.enable")
    name, value = web.cookie.split("=", 1)
    chrome.call("Network.setCookie", name=name, value=value, url=web.base)
    chrome.call("Page.navigate", url=f"{web.base}/#/jobs?status=queued")
    chrome.reload()
    chrome.wait_for(f"document.querySelector('a[href=\"#/job/{job}\"]') !== null")
    assert not chrome.eval("[...document.querySelectorAll('main button')].some(b => b.textContent === 'Run next')")
    chrome.eval("[...document.querySelectorAll('main a')].find(a => a.textContent === 'Manage jobs & deliveries').click()")
    chrome.wait_for("document.querySelector('main h1')?.textContent === 'Manage jobs & deliveries'")
    assert chrome.eval("location.hash.includes('status=queued') && location.hash.includes('manage=1')")
    assert chrome.eval("[...document.querySelectorAll('main button')].filter(b => b.textContent === 'Run next').length") == 2
    chrome.eval("[...document.querySelectorAll('main .tabs a')].find(a => a.textContent === 'Deliveries').click()")
    chrome.wait_for(f"document.querySelector('input[aria-label=\"Select delivery {delivery}\"]') !== null")
    assert chrome.eval("location.hash.includes('manage=1')")
    assert chrome.eval("[...document.querySelectorAll('main button')].filter(b => b.textContent === 'Redeliver').length") == 2
    chrome.eval("[...document.querySelectorAll('main a')].find(a => a.textContent === 'Jobs & events').click()")
    chrome.wait_for("document.querySelector('main h1')?.textContent === 'Jobs & events'")
    assert not chrome.eval("document.querySelector('main input[type=checkbox]')")

    web.cookie = ""
    assert web.req("POST", "/api/login", {"username": "scoped", "password": web.password})[0] == 200
    name, value = web.cookie.split("=", 1)
    chrome.call("Network.setCookie", name=name, value=value, url=web.base)
    chrome.call("Page.navigate", url=f"{web.base}/#/jobs?manage=1")
    chrome.reload()
    chrome.wait_for(f"document.querySelector('a[href=\"#/job/{job}\"]') !== null")
    assert chrome.eval(f"document.querySelector('a[href=\"#/job/{job}\"]').closest('tr').innerText.includes('Run next')")
    assert not chrome.eval(f"document.querySelector('a[href=\"#/job/{other_job}\"]').closest('tr').innerText.includes('Run next')")
    chrome.eval(f"[...document.querySelector('a[href=\"#/job/{job}\"]').closest('tr').querySelectorAll('button')].find(b => b.textContent === 'Run next').click()")
    chrome.wait_for(f"document.querySelector('a[href=\"#/job/{job}\"]')?.closest('tr').innerText.includes('Normal')")
    assert web.db.one("SELECT priority FROM jobs WHERE id=?", (job,))["priority"] == 10
    chrome.eval("[...document.querySelectorAll('main .tabs a')].find(a => a.textContent === 'Deliveries').click()")
    chrome.wait_for(f"document.querySelector('input[aria-label=\"Select delivery {delivery}\"]') !== null")
    assert not chrome.eval(f"document.querySelector('input[aria-label=\"Select delivery {other_delivery}\"]')")
    assert not chrome.eval("[...document.querySelectorAll('main button')].some(b => b.textContent === 'Redeliver')")
    chrome.eval("document.querySelector('input[aria-label=\"Select all replayable deliveries on page\"]').click()")
    assert chrome.eval(f"document.querySelector('input[aria-label=\"Select delivery {delivery}\"]').checked")

    web.cookie = ""
    assert web.req("POST", "/api/login", {"username": "viewer", "password": web.password})[0] == 200
    name, value = web.cookie.split("=", 1)
    chrome.call("Network.setCookie", name=name, value=value, url=web.base)
    chrome.call("Page.navigate", url=f"{web.base}/#/jobs?tab=deliveries&manage=1")
    chrome.reload()
    chrome.wait_for("document.querySelector('main').innerText.includes('d1')")
    assert not chrome.eval("document.querySelector('main input[type=checkbox]')")
    assert not chrome.eval("document.querySelector('main').innerText.includes('Manage jobs & deliveries')")


def test_run_now_executes_only_the_selected_job_without_background_workers(web: Harness, chrome: CDP) -> None:
    p = make_project(web)
    first = jobs.enqueue(web.db, p["id"], "review_pr", "1")
    selected = jobs.enqueue(web.db, p["id"], "review_pr", "2")
    web.app.setup_token = ""
    chrome.call("Runtime.enable")
    name, value = web.cookie.split("=", 1)
    chrome.call("Network.setCookie", name=name, value=value, url=web.base)
    chrome.call("Page.navigate", url=f"{web.base}/#/jobs?manage=1")
    chrome.reload()
    row = f"document.querySelector('a[href=\"#/job/{selected}\"]')?.closest('tr')"
    chrome.wait_for(f"{row} && [...{row}.querySelectorAll('button')].some(b => b.textContent === 'Run now')")
    chrome.eval(f"[...{row}.querySelectorAll('button')].find(b => b.textContent === 'Run now').click()")
    chrome.wait_for(f"document.body.innerText.includes('Job #{selected} started')")
    web.worker._manual_thread.join(timeout=10)
    assert web.db.one("SELECT status FROM jobs WHERE id=?", (selected,))["status"] == "done"
    assert web.db.one("SELECT status FROM jobs WHERE id=?", (first,))["status"] == "queued"
    assert web.db.one("SELECT target_ref FROM outbox WHERE job_id=?", (selected,))["target_ref"] == "2"


def test_retention_cleanup_is_separate_from_audit_browsing(web: Harness, chrome: CDP) -> None:
    p = make_project(web, retention_days=30)
    web.db.x("INSERT INTO events(project_id, delivery_id, kind, status, received_at) VALUES (?,?,?,?,?)",
             (p["id"], "old", "issue", "queued", "2001-01-01T00:00:00+00:00"))
    web.db.audit("admin", "needle", "example")
    accounts.create(web.db, "viewer", web.password, "viewer")
    web.app.setup_token = ""
    chrome.call("Runtime.enable")
    name, value = web.cookie.split("=", 1)
    chrome.call("Network.setCookie", name=name, value=value, url=web.base)
    chrome.call("Page.navigate", url=f"{web.base}/#/audit?q=needle")
    chrome.reload()
    chrome.wait_for("document.querySelector('main').innerText.includes('needle')")
    assert not chrome.eval("[...document.querySelectorAll('main button')].some(b => b.textContent === 'Run cleanup now')")
    assert chrome.eval("document.querySelector('main a[download]').getAttribute('href').includes('q=needle')")
    chrome.eval("[...document.querySelectorAll('main a')].find(a => a.textContent === 'Retention cleanup').click()")
    chrome.wait_for("document.querySelector('main h1')?.textContent === 'Retention cleanup'")
    assert chrome.eval("location.hash.includes('q=needle')")
    chrome.eval("[...document.querySelectorAll('main button')].find(b => b.textContent === 'Run cleanup now').click()")
    answer(chrome, "Cancel")
    assert web.db.one("SELECT 1 FROM events WHERE delivery_id='old'")
    chrome.eval("[...document.querySelectorAll('main button')].find(b => b.textContent === 'Run cleanup now').click()")
    answer(chrome, "Delete old data")
    chrome.wait_for("document.querySelector('#toasts').innerText.includes('Removed 1 events')")
    assert not web.db.one("SELECT 1 FROM events WHERE delivery_id='old'")
    assert web.db.one("SELECT 1 FROM audit WHERE action='cleanup_now'")
    chrome.eval("document.querySelector('main a').click()")
    chrome.wait_for("document.querySelector('main h1')?.textContent === 'Audit log'")
    assert chrome.eval("document.querySelector('main input[type=search]').value") == "needle"

    web.cookie = ""
    assert web.req("POST", "/api/login", {"username": "viewer", "password": web.password})[0] == 200
    name, value = web.cookie.split("=", 1)
    chrome.call("Network.setCookie", name=name, value=value, url=web.base)
    chrome.call("Page.navigate", url=f"{web.base}/#/audit/maintenance")
    chrome.reload()
    chrome.wait_for("document.querySelector('main').innerText.includes('Only administrators can run cleanup.')")
    assert not chrome.eval("[...document.querySelectorAll('main button')].some(b => b.textContent === 'Run cleanup now')")


def test_tables_fit_a_phone(web: Harness, chrome: CDP) -> None:
    pid = make_project(web)["id"]
    web.db.log_delivery(pid, "d1", "pull_request", "queued", 200, "", "203.0.113.9", 1234)
    web.app.setup_token = ""
    chrome.call("Runtime.enable")
    name, value = web.cookie.split("=", 1)
    chrome.call("Network.setCookie", name=name, value=value, url=web.base)
    chrome.call("Emulation.setDeviceMetricsOverride", width=390, height=800, deviceScaleFactor=1, mobile=True)
    web.db.add_outbox(pid, None, "issue_triage", "22", body="Mobile draft", title="Mobile review")
    chrome.call("Page.navigate", url=f"{web.base}/#/queue")
    chrome.wait_for("document.querySelector('.queue-item button') !== null")
    chrome.eval("document.querySelector('.queue-item button').click()")
    chrome.wait_for("document.querySelector('.review .back')?.offsetWidth > 0")
    assert chrome.eval("document.querySelector('.inbox').offsetWidth === 0 && document.documentElement.scrollWidth <= innerWidth")
    chrome.eval("document.querySelector('.review .back').click()")
    assert chrome.eval("document.querySelector('.inbox').offsetWidth > 0 && document.querySelector('.reader').offsetWidth === 0")
    chrome.call("Page.navigate", url=f"{web.base}/#/users")
    chrome.reload()
    chrome.wait_for("document.querySelector('.stack td[data-label]') !== null")
    # every Delete button lies inside the viewport, with no sideways scrolling of the table or the page
    assert chrome.eval("[...document.querySelectorAll('.stack button')].filter((b) => b.textContent === 'Delete').every((b) => b.getBoundingClientRect().right <= innerWidth)")
    assert chrome.eval("document.documentElement.scrollWidth <= innerWidth")
    for route in ("projects", "audit", "channels", "dashboard", "jobs?tab=deliveries"):  # tables of other pages stack as well and never widen the page
        chrome.call("Page.navigate", url=f"{web.base}/#/{route}")
        chrome.reload()
        chrome.wait_for("document.querySelector('main h1') !== null && !document.querySelector('main').textContent.includes('Loading…')")
        assert chrome.eval("document.documentElement.scrollWidth <= innerWidth"), route
        assert chrome.eval("[...document.querySelectorAll('.table-wrap')].every((t) => t.classList.contains('stack'))"), route
    assert chrome.eval("document.querySelectorAll('.stack td[data-label=Received]').length === 1")


def test_bugzilla_product_picker_replaces_an_invalid_product(web: Harness, chrome: CDP) -> None:

    web.app.setup_token = ""
    name, value = web.cookie.split("=", 1)
    chrome.call("Network.setCookie", name=name, value=value, url=web.base)
    server = MockForge()
    product = "Samba 4.1 and newer"
    try:
        server.responses["GET", "/rest.cgi/product"] = {"products": [{"name": product}]}
        p = web.req("POST", "/api/projects", {"slug": "bz", "forge": "bugzilla", "repo": "samba-bugzilla", "host": server.url})[1]
        chrome.call("Page.navigate", url=f"{web.base}/#/projects/{p['id']}/settings")
        chrome.reload()
        chrome.wait_for("document.querySelector('form.settings') !== null")
        chrome.eval("[...document.querySelectorAll('.settings button')].find(b => b.textContent.includes('load products')).click()")
        chrome.wait_for("document.querySelector('main').innerText.includes('was not found')")
        save = "document.querySelector('form.settings button[type=submit]')"
        assert chrome.eval(f"{save}.disabled")
        chrome.eval("(() => { const s = document.querySelector('.settings option[value=\"Samba 4.1 and newer\"]').parentElement;"
                    "s.selectedIndex = 1; s.dispatchEvent(new Event('input', {bubbles:true})); })()")
        chrome.eval(f"{save}.click()")
        chrome.wait_for("document.querySelector('#toasts').innerText.includes('Project saved')")
        assert web.req("GET", f"/api/projects/{p['id']}")[1]["repo"] == product
    finally:
        server.srv.shutdown()


def test_settings_show_the_needinfo_section_for_bugzilla_projects(web: Harness, chrome: CDP) -> None:
    web.app.setup_token = ""
    chrome.call("Runtime.enable")
    name, value = web.cookie.split("=", 1)
    chrome.call("Network.setCookie", name=name, value=value, url=web.base)
    bz = web.req("POST", "/api/projects", {"slug": "bz", "name": "BZ", "forge": "bugzilla", "repo": "Fedora", "host": "https://bugzilla.example.org"})[1]
    gh = web.req("POST", "/api/projects", {"slug": "gh", "name": "GH", "forge": "github", "repo": "o/r"})[1]
    steps = "[...document.querySelectorAll('.sections li:not([hidden])')].map((l) => l.innerText).join()"
    chrome.call("Page.navigate", url=f"{web.base}/#/projects/{gh['id']}/settings")
    chrome.reload()
    chrome.wait_for("document.querySelector('form.settings') !== null")
    assert "Needinfo" not in chrome.eval(steps)
    chrome.call("Page.navigate", url=f"{web.base}/#/projects/{bz['id']}/settings")
    chrome.reload()
    chrome.wait_for("document.querySelector('form.settings') !== null")
    assert chrome.eval(steps) == "Project,Pull requests,Behaviour,Needinfo,Model,Webhook"
    assert chrome.eval("document.querySelector('main').innerText.includes('Bugzilla API key')")
    assert not chrome.eval("document.querySelector('main').innerText.includes('Triage one bug')")
    chrome.eval("[...document.querySelectorAll('.sections button')].find((a) => a.textContent === 'Needinfo').click()")
    chrome.wait_for("document.querySelector('.wizard-step:not([hidden]) h2').textContent === 'Needinfo'")
    chrome.eval("(() => { const b = [...document.querySelectorAll('.wizard-step:not([hidden]) input[type=checkbox]')][0]; b.click(); })()")
    chrome.eval("document.querySelector('form.settings button[type=submit]').click()")
    for _ in range(40):
        if web.req("GET", f"/api/projects/{bz['id']}")[1]["policy"]["needinfo_flag"]:
            break
        time.sleep(0.1)
    assert web.req("GET", f"/api/projects/{bz['id']}")[1]["policy"]["needinfo_flag"]


def test_wizard_asks_for_escalation_quorum_and_stale_reminders(web: Harness, chrome: CDP) -> None:
    web.app.setup_token = ""
    chrome.call("Runtime.enable")
    name, value = web.cookie.split("=", 1)
    chrome.call("Network.setCookie", name=name, value=value, url=web.base)
    chrome.call("Page.navigate", url=f"{web.base}/#/projects/new")
    chrome.reload()
    chrome.wait_for("document.querySelector('form.wizard') !== null")
    submit = "document.querySelector('form.wizard button[type=submit]').click()"
    fill = lambda sel, v: chrome.eval(f"(() => {{ const e = document.querySelector({json.dumps(sel)}); e.value = {json.dumps(v)}; "  # noqa: E731
                                      "e.dispatchEvent(new Event('input', {bubbles: true})); })()")
    by_label = lambda text, v: chrome.eval(  # noqa: E731
        "(() => { const l = [...document.querySelectorAll('.wizard-step:not([hidden]) label')].find((x) => x.textContent.startsWith(" + json.dumps(text) + ")); "
        f"const e = document.getElementById(l.htmlFor) || l.querySelector('input'); e.value = {json.dumps(v)}; e.dispatchEvent(new Event('input', {{bubbles: true}})); }})()")
    visible = lambda text: chrome.eval(  # noqa: E731
        "[...document.querySelectorAll('.wizard-step:not([hidden]) label')].some((x) => x.textContent.startsWith(" + json.dumps(text) + ") && !x.closest('[hidden]'))")
    fill("input[placeholder='owner/name or group/project']", "acme/Gadgets")
    chrome.eval(submit)
    chrome.wait_for("document.querySelector('.wizard-step:not([hidden]) h2').textContent === 'Pull requests'")
    chrome.eval("document.querySelector('form.wizard button[type=submit]').click()")
    chrome.wait_for("document.querySelector('.wizard-step:not([hidden]) h2').textContent === 'What it does'")
    assert not visible("Escalate after") and not visible("Propose closing after")  # only asked once there is someone / something to act on
    by_label("Escalate to", "eve")
    by_label("Escalate after", "4")
    by_label("Approvals needed", "2")
    by_label("Approvals to close", "3")
    by_label("Remind about idle issues", "30")
    assert visible("Propose closing after")
    by_label("Propose closing after", "14")
    for _ in range(3):
        chrome.eval(submit)
    chrome.wait_for("location.hash.startsWith('#/projects/') && location.hash !== '#/projects/new'")
    made = next(x for x in web.req("GET", "/api/projects")[1]["items"] if x["slug"] == "gadgets")
    pol = web.req("GET", f"/api/projects/{made['id']}")[1]["policy"]
    assert (pol["escalate_to"], pol["escalate_after_hours"], pol["approvals_required"], pol["close_approvals_required"]) == (["eve"], 4, 2, 3)
    assert (pol["stale_days"], pol["stale_close_days"]) == (30, 14)


def test_needinfo_dashboard_has_project_reporter_and_state_filters(web: Harness, chrome: CDP) -> None:
    web.app.setup_token = ""
    chrome.call("Runtime.enable")
    name, value = web.cookie.split("=", 1)
    chrome.call("Network.setCookie", name=name, value=value, url=web.base)
    web.req("POST", "/api/projects", {"slug": "bz", "name": "BZ", "forge": "bugzilla", "repo": "Fedora", "host": "https://bugzilla.example.org"})
    chrome.call("Page.navigate", url=f"{web.base}/#/needinfo?who=zed")
    chrome.reload()
    chrome.wait_for("document.querySelector('.filters') !== null")
    assert chrome.eval("[...document.querySelectorAll('.filters label')].map((l) => l.firstChild.textContent).join()") == "Project,State,Reporter"
    assert chrome.eval("document.querySelector('.filters input[type=search]').value") == "zed"
    assert "BZ" in chrome.eval("document.querySelector('.filters select').innerText")
    chrome.eval("[...document.querySelectorAll('main a')].find(a => a.textContent === 'Manage needinfo').click()")
    chrome.wait_for("document.querySelector('.filters a[download]') !== null")
    assert chrome.eval("document.querySelector('.filters a[download]').getAttribute('href')") == "/api/needinfo/export?who=zed"  # follows the filters
    assert "No open needinfo requests" in chrome.eval("document.querySelector('main, #main').innerText")
    assert chrome.eval("[...document.querySelectorAll('button')].some((b) => b.textContent === 'Send reminder to selected')")
    assert chrome.eval("[...document.querySelectorAll('button')].some((b) => b.textContent === 'Reassign selected…')")
    assert chrome.eval("[...document.querySelectorAll('button')].some((b) => b.textContent === 'Set reminder message…')")
    assert chrome.eval("[...document.querySelectorAll('button')].some((b) => b.textContent === 'Snooze selected…')")
    assert chrome.eval("[...document.querySelectorAll('button')].some((b) => b.textContent === 'Add audit note…')")
    assert chrome.eval("[...document.querySelectorAll('button')].some((b) => b.textContent === 'Show audit notes')")
    assert chrome.eval("[...document.querySelectorAll('button')].some((b) => b.textContent === 'Export audit notes')")
    assert chrome.eval("[...document.querySelectorAll('button')].some((b) => b.textContent === 'Delete audit notes')")
    assert chrome.eval("[...document.querySelectorAll('button')].some((b) => b.textContent === 'Close selected as incomplete')")
    assert chrome.eval("[...document.querySelectorAll('button')].some((b) => b.textContent === 'Drop pending reminders')")


def test_invitation_survives_single_sign_on(web: Harness, chrome: CDP) -> None:
    from rrm.web.oidc import OIDC

    class LocalIdP(FakeIdP):
        """Its sign-in page returns to the callback at once."""
        def __call__(self, url: str, data: dict[str, str] | None = None) -> dict[str, Any]:
            out = super().__call__(url, data)
            if "authorization_endpoint" in out:
                out["authorization_endpoint"] = f"{web.base}/api/oidc/callback?code=x&page="
            return out

    idp = LocalIdP()
    web.app.public_url, web.app.setup_token = web.base, ""
    web.app.oidc = OIDC("https://idp.example", "rrm", "", fetch=idp)
    authorize = web.app.oidc.authorize_url

    def authorize_url(redirect_uri: str) -> tuple[str, dict[str, str]]:
        url, rec = authorize(redirect_uri)
        idp.claims = {"iss": "https://idp.example", "aud": "rrm", "exp": time.time() + 60, "nonce": rec["nonce"], "sub": "u1", "email": "dana@corp.example"}
        return url, rec
    web.app.oidc.authorize_url = authorize_url  # type: ignore[method-assign]
    p = make_project(web)
    token = web.req("POST", f"/api/projects/{p['id']}/invites", {"role": "viewer"})[1]["token"]
    chrome.call("Page.navigate", url=f"{web.base}/#/invite/{token}")
    for tag, label in (("a", "Sign in with single sign-on"), ("button", "Join project")):
        control = f"[...document.querySelectorAll('main {tag}')].find((x) => x.textContent === '{label}')"
        chrome.wait_for(f"{control} !== undefined")
        chrome.eval(f"{control}.click()")
    chrome.wait_for("document.querySelector('main h1')?.textContent === 'Projects' && document.querySelector('main').innerText.includes('Demo')")
    assert [(m["username"], m["role"]) for m in web.db.members(p["id"])] == [("dana@corp.example", "viewer")]


def test_invitation_link_creates_a_confined_account(web: Harness, chrome: CDP) -> None:
    p = make_project(web)
    web.req("POST", "/api/projects", {"slug": "hidden", "name": "Hidden", "forge": "github", "repo": "acme/hidden"})
    web.app.setup_token = ""
    chrome.call("Runtime.enable")
    chrome.call("Log.enable")
    name, value = web.cookie.split("=", 1)
    chrome.call("Network.setCookie", name=name, value=value, url=web.base)
    chrome.call("Page.navigate", url=f"{web.base}/#/projects/{p['id']}/administration")
    create = "[...document.querySelectorAll('main button')].find((b) => b.textContent === 'Create invitation')"
    chrome.wait_for(f"{create} !== undefined")
    chrome.eval(f"{create}.click()")
    link = chrome.wait_for("[...document.querySelectorAll('main code')].map((c) => c.textContent).find((x) => x.includes('/#/invite/'))")
    assert link.startswith(web.base)
    assert chrome.eval("document.querySelector('main').innerText.includes('0 / 1')")
    # opened while signed in: asks first, and is not used up by someone who has the access already
    join = "[...document.querySelectorAll('main button')].find((b) => b.textContent === 'Join project')"
    chrome.eval(f"location.href = {json.dumps(link)}")
    chrome.wait_for(f"{join} !== undefined")
    chrome.eval(f"{join}.click()")
    chrome.wait_for("document.body.innerText.includes('you already have this access')")

    chrome.call("Network.clearBrowserCookies")
    chrome.call("Page.navigate", url=link.replace("/#", "/?first#"))  # another query, or only the hash changes and nothing loads
    chrome.wait_for("document.querySelector('main').innerText.includes('You are invited to the project Demo as viewer.')")
    chrome.eval(f"""(() => {{ const [u, p] = document.querySelectorAll('main form input'); u.value = 'ann'; p.value = {json.dumps(web.password)};
        document.querySelector('main form button').click(); }})()""")
    chrome.wait_for("document.querySelector('main h1')?.textContent === 'Projects' && document.querySelector('main').innerText.includes('Demo')")
    assert chrome.eval("location.hash") == "#/projects"
    assert not chrome.eval("document.querySelector('main').innerText.includes('Hidden')")
    for route in ("dashboard", "workflow", "needinfo", "queue", "jobs", "account", f"projects/{p['id']}"):
        chrome.eval(f"location.hash = '#/{route}'")
        chrome.wait_for("!document.querySelector('main').hasAttribute('aria-busy') && document.querySelector('main h1') !== null")
        assert not chrome.eval("document.querySelector('main .error') !== null"), route
    bad = [e for e in chrome.events if e.get("method") == "Runtime.exceptionThrown"
           or (e.get("method") == "Log.entryAdded" and " 403 " in e["params"]["entry"].get("text", ""))]
    assert not bad, bad

    chrome.call("Network.clearBrowserCookies")
    chrome.call("Page.navigate", url=link.replace("/#", "/?second#"))
    chrome.wait_for("document.querySelector('main h1')?.textContent === 'This invitation does not work'")
    chrome.eval("document.querySelector('main a').click()")
    chrome.wait_for("document.querySelector('main h1')?.textContent === 'Sign in'")

    # an existing account signs in from the invitation and is brought back to it
    hidden = web.db.one("SELECT id FROM projects WHERE slug='hidden'")["id"]
    token = web.req("POST", f"/api/projects/{hidden}/invites", {"role": "approver"})[1]["token"]
    chrome.call("Page.navigate", url=f"{web.base}/?third#/invite/{token}")
    signin = "[...document.querySelectorAll('main a')].find((a) => a.textContent === 'Sign in with an existing account')"
    chrome.wait_for(f"document.querySelector('main h1')?.textContent === 'Create your account' && {signin} !== undefined")
    chrome.eval(f"{signin}.click()")
    chrome.wait_for("document.querySelector('main h1')?.textContent === 'Sign in'")
    chrome.eval(f"""(() => {{ const [u, p] = document.querySelectorAll('main form input'); u.value = 'ann'; p.value = {json.dumps(web.password)};
        document.querySelector('main form button').click(); }})()""")
    chrome.wait_for(f"{join} !== undefined")
    assert chrome.eval("document.title") == "Join a project · RRM"
    chrome.eval(f"{join}.click()")
    chrome.wait_for("document.querySelector('main h1')?.textContent === 'Projects' && document.querySelector('main').innerText.includes('Hidden')")
    assert chrome.eval("location.hash === '#/projects' && sessionStorage.length === 0")
