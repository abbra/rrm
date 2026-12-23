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
            try:
                v = self.eval(js)
            except RuntimeError:  # the page is mid-reload, or the element is not there yet
                v = None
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
    for route in ("dashboard", "workflow", "queue", "projects", "jobs", "users", "audit", "channels", f"jobs/{item['id']}"):
        chrome.call("Page.navigate", url=f"{web.base}/#/{route}")
        chrome.eval("location.reload()")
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


def test_issue_technical_assessment_is_visible_and_not_html(web: Harness, chrome: CDP) -> None:  # noqa: F811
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


def test_queue_rereview_enqueues_pr_and_issue_for_project_admins(web: Harness, chrome: CDP) -> None:  # noqa: F811
    p = make_project(web)
    pr = web.db.add_outbox(p["id"], None, "pr_review", "7", title="Pull request", body="Review")
    issue = web.db.add_outbox(p["id"], None, "issue_triage", "22", title="Issue", body="Triage")
    web.db.create_user("scoped", "correct horse", "viewer")
    assert web.req("PUT", f"/api/projects/{p['id']}/members", {"username": "scoped", "role": "admin"})[0] == 200
    web.db.create_user("viewer", "correct horse", "viewer")
    web.app.setup_token = ""
    chrome.call("Runtime.enable")

    def open_item(item: int) -> None:
        chrome.call("Page.navigate", url=f"{web.base}/#/queue?item={item}")
        chrome.eval("location.reload()")
        chrome.wait_for(f"location.hash.includes('item={item}') && document.querySelector('.review') !== null")

    def login_as(user: str) -> None:
        web.cookie = ""
        assert web.req("POST", "/api/login", {"username": user, "password": "correct horse"})[0] == 200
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


def test_new_project_wizard_places_issues_and_pull_requests_on_different_forges(web: Harness, chrome: CDP) -> None:  # noqa: F811
    web.app.setup_token = ""
    chrome.call("Runtime.enable")
    name, value = web.cookie.split("=", 1)
    chrome.call("Network.setCookie", name=name, value=value, url=web.base)
    chrome.call("Page.navigate", url=f"{web.base}/#/projects/new")
    chrome.eval("location.reload()")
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
    for _ in range(4):
        chrome.eval(nxt)
    chrome.wait_for(f"{step}.querySelector('h2').textContent === 'Connect'")
    assert chrome.eval(f"{step}.innerText.includes('Issue forge URL')")
    chrome.eval(nxt)
    chrome.wait_for("location.hash.startsWith('#/projects/') && location.hash !== '#/projects/new'")
    made = web.req("GET", "/api/projects")[1]["items"][0]
    p = web.req("GET", f"/api/projects/{made['id']}")[1]
    assert (p["forge"], p["repo"]) == ("github", "freeipa/freeipa")
    assert (p["tracker"]["forge"], p["tracker"]["host"], p["tracker"]["repo"]) == ("forgejo", "https://codeberg.org", "freeipa/freeipa")
    assert p["policy"]["review_prs"] is True


def test_new_project_wizard_reveals_steps_and_creates_the_project(web: Harness, chrome: CDP) -> None:  # noqa: F811
    web.app.setup_token = ""
    chrome.call("Runtime.enable")
    name, value = web.cookie.split("=", 1)
    chrome.call("Network.setCookie", name=name, value=value, url=web.base)
    chrome.call("Page.navigate", url=f"{web.base}/#/projects/new")
    chrome.eval("location.reload()")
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


def test_new_project_wizard_saves_its_lens_and_price_fields_in_the_policy(web: Harness, chrome: CDP) -> None:  # noqa: F811
    web.app.setup_token = ""
    chrome.call("Runtime.enable")
    name, value = web.cookie.split("=", 1)
    chrome.call("Network.setCookie", name=name, value=value, url=web.base)
    chrome.call("Page.navigate", url=f"{web.base}/#/projects/new")
    chrome.eval("location.reload()")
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
    assert pol["lens_synthesis"] is True and pol["publish"] == {"pr_review": "manual", "issue_triage": "manual"}  # the rest keeps the wizard's choices


def test_wizard_starts_from_a_preset_and_saves_one(web: Harness, chrome: CDP) -> None:  # noqa: F811
    web.app.setup_token = ""
    web.db.save_preset({"name": "Careful", "description": "two lenses", "llm": {"provider": "ollama", "model": "llama3:8b", "base_url": "http://gpu:11434"},
                        "policy": {"lenses": ["security", "tests"], "lens_models": ["tests: small"], "llm_prices": ["small: 1 2"], "lens_synthesis": False,
                                   "synthesis_model": "small", "llm_price_in": 3}})
    chrome.call("Runtime.enable")
    name, value = web.cookie.split("=", 1)
    chrome.call("Network.setCookie", name=name, value=value, url=web.base)
    chrome.call("Page.navigate", url=f"{web.base}/#/projects/new")
    chrome.eval("location.reload()")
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


def test_presets_are_renamed_and_edited_on_the_projects_page(web: Harness, chrome: CDP) -> None:  # noqa: F811
    web.app.setup_token = ""
    web.db.save_preset({"name": "Careful", "llm": {"provider": "anthropic", "model": "big"}, "policy": {"lenses": ["security"]}})
    chrome.call("Runtime.enable")
    name, value = web.cookie.split("=", 1)
    chrome.call("Network.setCookie", name=name, value=value, url=web.base)
    chrome.call("Page.navigate", url=f"{web.base}/#/projects")
    chrome.eval("location.reload()")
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


def test_bugzilla_wizard_has_a_needinfo_step_that_other_forges_skip(web: Harness, chrome: CDP) -> None:  # noqa: F811
    web.app.setup_token = ""
    chrome.call("Runtime.enable")
    name, value = web.cookie.split("=", 1)
    chrome.call("Network.setCookie", name=name, value=value, url=web.base)
    chrome.call("Page.navigate", url=f"{web.base}/#/projects/new")
    chrome.eval("location.reload()")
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


def test_add_user_and_channel_wizards(web: Harness, chrome: CDP) -> None:  # noqa: F811
    web.app.setup_token = ""
    chrome.call("Runtime.enable")
    name, value = web.cookie.split("=", 1)
    chrome.call("Network.setCookie", name=name, value=value, url=web.base)
    step = "document.querySelector('.panel.add .wizard-step:not([hidden])')"
    submit = "document.querySelector('.panel.add button[type=submit]')"

    def open_panel(route: str, label: str) -> None:
        chrome.call("Page.navigate", url=f"{web.base}/#/{route}")
        chrome.eval("location.reload()")
        chrome.wait_for(f"[...document.querySelectorAll('.panel.add button')].some((b) => b.textContent.startsWith('{label}'))")
        chrome.eval(f"[...document.querySelectorAll('.panel.add button')].find((b) => b.textContent.startsWith('{label}')).click()")
        chrome.wait_for("document.querySelector('.panel.add form.wizard') !== null")

    def set_(sel: str, v: str, ev: str = "input") -> None:
        chrome.eval(f"(() => {{ const e = document.querySelector({json.dumps(sel)}); e.value = {json.dumps(v)}; e.dispatchEvent(new Event({json.dumps(ev)}, {{bubbles: true}})); }})()")

    # user: the password field appears once there is a username; two steps; created with the chosen role
    open_panel("users", "Add user")
    assert chrome.eval(f"{step}.innerText.includes('Password')") is False
    set_(".panel.add input[type=text]", "newbie")
    assert chrome.eval(f"{step}.innerText.includes('Password') && {submit}.disabled")
    set_(".panel.add input[type=password]", "long enough pw")
    chrome.eval(f"{submit}.click()")
    chrome.wait_for(f"{step}.querySelector('h2').textContent === 'Access'")
    set_(".panel.add select", "approver", "change")
    assert chrome.eval(f"{step}.innerText.includes('approve, drop')")
    chrome.eval(f"{submit}.click()")
    chrome.wait_for("document.body.innerText.includes('newbie')")
    assert [u["role"] for u in web.req("GET", "/api/users")[1]["items"] if u["username"] == "newbie"] == ["approver"]

    # channel: the secret is asked for only by kinds that sign or authenticate
    open_panel("channels", "Add channel")
    chrome.eval(f"{submit}.click()")  # slack
    assert chrome.eval(f"!{step}.innerText.includes('Signing secret')")
    chrome.eval("document.querySelector('.panel.add .stepper a').click()")
    set_(".panel.add select", "webhook", "change")
    chrome.eval(f"{submit}.click()")
    assert chrome.eval(f"{step}.innerText.includes('Signing secret')")
    set_("#ch-target", "https://example.org/hook")
    assert chrome.eval(f"{submit}.disabled")  # secret too short
    set_("#ch-secret", "s" * 16)
    chrome.eval(f"{submit}.click()")
    chrome.wait_for(f"{step}.querySelector('h2').textContent === 'When'")
    chrome.eval(f"{submit}.click()")
    chrome.wait_for("document.body.innerText.includes('webhook')")
    ch = web.req("GET", "/api/channels")[1]["items"]
    assert [(c["kind"], c["events"]) for c in ch] == [("webhook", ["outbox_pending"])]


def test_team_and_project_edit_wizards(web: Harness, chrome: CDP) -> None:  # noqa: F811
    p = make_project(web)
    web.app.setup_token = ""
    chrome.call("Runtime.enable")
    name, value = web.cookie.split("=", 1)
    chrome.call("Network.setCookie", name=name, value=value, url=web.base)
    step = "document.querySelector('.wizard-step:not([hidden])')"
    submit = "[...document.querySelectorAll('form.wizard button[type=submit]')].pop()"

    def go(route: str, ready: str) -> None:
        chrome.call("Page.navigate", url=f"{web.base}/#/{route}")
        chrome.eval("location.reload()")
        chrome.wait_for(ready)

    def set_(sel: str, v: str, ev: str = "input") -> None:
        chrome.eval(f"(() => {{ const e = document.querySelector({json.dumps(sel)}); e.value = {json.dumps(v)}; e.dispatchEvent(new Event({json.dumps(ev)}, {{bubbles: true}})); }})()")

    # team: quota fields appear only when limits are asked for; ticked members are added with their role
    go("users", "[...document.querySelectorAll('.panel.add button')].some((b) => b.textContent.startsWith('Add team'))")
    chrome.eval("[...document.querySelectorAll('.panel.add button')].find((b) => b.textContent.startsWith('Add team')).click()")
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

    # project edit: every step is open at once, nothing else changes when one field is saved
    before = web.req("GET", f"/api/projects/{p['id']}")[1]
    go(f"projects/{p['id']}", "document.querySelector('form.wizard') !== null")
    assert chrome.eval("[...document.querySelectorAll('.stepper li')].map((l) => l.innerText).join()") == "Project,Pull requests,Behaviour,Model,Webhook"
    assert chrome.eval("document.querySelectorAll('.stepper a').length") == 4  # all but the current step are links
    set_("form.wizard input[type=text]", "Renamed")
    chrome.eval(f"{submit}.click()")
    chrome.wait_for("document.querySelector('main h1').textContent === 'Renamed'")
    after = web.req("GET", f"/api/projects/{p['id']}")[1]
    assert after["name"] == "Renamed" and {**after, "name": ""} == {**before, "name": ""}


def test_tables_fit_a_phone(web: Harness, chrome: CDP) -> None:  # noqa: F811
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
    chrome.eval("location.reload()")
    chrome.wait_for("document.querySelector('.stack td[data-label]') !== null")
    # every Delete button lies inside the viewport, with no sideways scrolling of the table or the page
    assert chrome.eval("[...document.querySelectorAll('.stack button')].filter((b) => b.textContent === 'Delete').every((b) => b.getBoundingClientRect().right <= innerWidth)")
    assert chrome.eval("document.documentElement.scrollWidth <= innerWidth")
    for route in ("projects", "audit", "channels", "dashboard", "jobs?tab=deliveries"):  # tables of other pages stack as well and never widen the page
        chrome.call("Page.navigate", url=f"{web.base}/#/{route}")
        chrome.eval("location.reload()")
        chrome.wait_for("document.querySelector('main h1') !== null && !document.querySelector('main').textContent.includes('Loading…')")
        assert chrome.eval("document.documentElement.scrollWidth <= innerWidth"), route
        assert chrome.eval("[...document.querySelectorAll('.table-wrap')].every((t) => t.classList.contains('stack'))"), route
    assert chrome.eval("document.querySelectorAll('.stack td[data-label=Received]').length === 1")


def test_bugzilla_product_picker_replaces_an_invalid_product(web: Harness, chrome: CDP) -> None:  # noqa: F811
    from test_forges_rest import MockForge

    web.app.setup_token = ""
    name, value = web.cookie.split("=", 1)
    chrome.call("Network.setCookie", name=name, value=value, url=web.base)
    server = MockForge()
    product = "Samba 4.1 and newer"
    try:
        server.responses["GET", "/rest.cgi/product"] = {"products": [{"name": product}]}
        p = web.req("POST", "/api/projects", {"slug": "bz", "forge": "bugzilla", "repo": "samba-bugzilla", "host": server.url})[1]
        chrome.call("Page.navigate", url=f"{web.base}/#/projects/{p['id']}")
        chrome.eval("location.reload()")
        chrome.wait_for("document.querySelector('form.wizard') !== null")
        chrome.eval("[...document.querySelectorAll('.wizard button')].find(b => b.textContent.includes('load products')).click()")
        chrome.wait_for("document.querySelector('main').innerText.includes('was not found')")
        save = "document.querySelector('form.wizard button[type=submit]')"
        assert chrome.eval(f"{save}.disabled")
        chrome.eval("(() => { const s = document.querySelector('.wizard option[value=\"Samba 4.1 and newer\"]').parentElement;"
                    "s.selectedIndex = 1; s.dispatchEvent(new Event('input', {bubbles:true})); })()")
        chrome.eval(f"{save}.click()")
        chrome.wait_for("document.querySelector('#toasts').innerText.includes('Project saved')")
        assert web.req("GET", f"/api/projects/{p['id']}")[1]["repo"] == product
    finally:
        server.srv.shutdown()


def test_edit_wizard_shows_the_needinfo_step_for_bugzilla_projects(web: Harness, chrome: CDP) -> None:  # noqa: F811
    web.app.setup_token = ""
    chrome.call("Runtime.enable")
    name, value = web.cookie.split("=", 1)
    chrome.call("Network.setCookie", name=name, value=value, url=web.base)
    bz = web.req("POST", "/api/projects", {"slug": "bz", "name": "BZ", "forge": "bugzilla", "repo": "Fedora", "host": "https://bugzilla.example.org"})[1]
    gh = web.req("POST", "/api/projects", {"slug": "gh", "name": "GH", "forge": "github", "repo": "o/r"})[1]
    steps = "[...document.querySelectorAll('.stepper li')].map((l) => l.innerText).join()"
    chrome.call("Page.navigate", url=f"{web.base}/#/projects/{gh['id']}")
    chrome.eval("location.reload()")
    chrome.wait_for("document.querySelector('form.wizard') !== null")
    assert "Needinfo" not in chrome.eval(steps)
    chrome.call("Page.navigate", url=f"{web.base}/#/projects/{bz['id']}")
    chrome.eval("location.reload()")
    chrome.wait_for("document.querySelector('form.wizard') !== null")
    assert chrome.eval(steps) == "Project,Pull requests,Behaviour,Needinfo,Model,Webhook"
    assert chrome.eval("document.querySelector('main').innerText.includes('Bugzilla API key')")
    assert chrome.eval("document.querySelector('main').innerText.includes('Triage bug')")
    chrome.eval("[...document.querySelectorAll('.stepper a')].find((a) => a.textContent === 'Needinfo').click()")
    chrome.wait_for("document.querySelector('.wizard-step:not([hidden]) h2').textContent === 'Needinfo'")
    chrome.eval("(() => { const b = [...document.querySelectorAll('.wizard-step:not([hidden]) input[type=checkbox]')][0]; b.click(); })()")
    chrome.eval("document.querySelector('form.wizard button[type=submit]').click()")
    for _ in range(40):
        if web.req("GET", f"/api/projects/{bz['id']}")[1]["policy"]["needinfo_flag"]:
            break
        time.sleep(0.1)
    assert web.req("GET", f"/api/projects/{bz['id']}")[1]["policy"]["needinfo_flag"]


def test_wizard_asks_for_escalation_quorum_and_stale_reminders(web: Harness, chrome: CDP) -> None:  # noqa: F811
    web.app.setup_token = ""
    chrome.call("Runtime.enable")
    name, value = web.cookie.split("=", 1)
    chrome.call("Network.setCookie", name=name, value=value, url=web.base)
    chrome.call("Page.navigate", url=f"{web.base}/#/projects/new")
    chrome.eval("location.reload()")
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


def test_needinfo_dashboard_has_project_reporter_and_state_filters(web: Harness, chrome: CDP) -> None:  # noqa: F811
    web.app.setup_token = ""
    chrome.call("Runtime.enable")
    name, value = web.cookie.split("=", 1)
    chrome.call("Network.setCookie", name=name, value=value, url=web.base)
    web.req("POST", "/api/projects", {"slug": "bz", "name": "BZ", "forge": "bugzilla", "repo": "Fedora", "host": "https://bugzilla.example.org"})
    chrome.call("Page.navigate", url=f"{web.base}/#/needinfo?who=zed")
    chrome.eval("location.reload()")
    chrome.wait_for("document.querySelector('.filters') !== null")
    assert chrome.eval("[...document.querySelectorAll('.filters label')].map((l) => l.firstChild.textContent).join()") == "Project,State,Reporter"
    assert chrome.eval("document.querySelector('.filters input[type=search]').value") == "zed"
    assert "BZ" in chrome.eval("document.querySelector('.filters select').innerText")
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
