"""Retake the web UI screenshots in docs/images from demo data (needs Chrome/Chromium and pytest; ImageMagick makes the files smaller).

Usage: python deploy/docs_screenshots.py [OUT_DIR]
"""
import base64
import json
import os
import secrets
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT / "src"), str(ROOT / "tests")]

from test_browser import CDP, CHROME, launch_chrome  # noqa: E402

from rrm.web import accounts  # noqa: E402
from rrm.web.db import WebDB  # noqa: E402
from rrm.web.secretbox import load_box  # noqa: E402
from rrm.web.server import App, make_server  # noqa: E402
from rrm.web.worker import Worker  # noqa: E402

FINDINGS = "document.querySelectorAll('.review .finding').length === 2"
STEP = "document.querySelector('.wizard-step:not([hidden]) h2')?.textContent"
NEXT = "document.querySelector('form.wizard button[type=submit]').click()"
REPO = "document.querySelector(\"input[placeholder='owner/name or group/project']\")"
SECTION = "[...document.querySelectorAll('.sections li')].find(e => e.textContent === 'Behaviour')"

# file name, route ({pr}: the demo review), height, then steps: wait until the condition holds, run the action
SHOTS = [
    ("overview", "dashboard", 720, [("document.querySelector('.attention a.need') !== null", "")]),
    ("review-findings", "queue?item={pr}", 800, [(FINDINGS, "")]),
    ("review-diff", "queue?item={pr}", 800, [
        (FINDINGS, "[...document.querySelectorAll('.finding button')].find(b => b.textContent === 'View in diff').click()"),
        ("document.querySelector('pre.diff .add') !== null", "")]),
    ("workflow", "workflow", 600, [("document.querySelector('main').innerText.includes('Awaiting a decision')", "")]),
    ("new-project", "projects/new", 720, [
        (f"{REPO} !== null", f"{REPO}.value = 'acme/widgets'; {REPO}.dispatchEvent(new Event('input', {{bubbles: true}})); {NEXT}"),
        (f"{STEP} === 'Pull requests'", NEXT),
        (f"{STEP} === 'What it does'", "document.activeElement.blur()")]),
    ("project-settings", "projects/{project}/settings", 720, [
        (f"!!{SECTION}", f"({SECTION}.querySelector('a, button') || {SECTION}).click()"),
        ("document.querySelector('main').innerText.includes('Open a section to change its rules.')", "")]),
]


def sign_in(base: str, password: str) -> tuple[str, str]:
    req = urllib.request.Request(f"{base}/api/login", data=json.dumps({"username": "anna", "password": password}).encode(),
                                 headers={"X-Requested-With": "rrm"})
    with urllib.request.urlopen(req) as r:
        name, value = r.headers["Set-Cookie"].split(";")[0].split("=", 1)
    return name, value


def take(chrome: CDP, base: str, out: Path, ids: dict[str, int]) -> None:
    for name, route, height, steps in SHOTS:
        chrome.call("Emulation.setDeviceMetricsOverride", width=1280, height=height, deviceScaleFactor=1.5, mobile=False)
        chrome.call("Page.navigate", url="about:blank")  # a full load per picture, so none starts from the previous one's state
        chrome.call("Page.navigate", url=f"{base}/#/{route.format(**ids)}")
        for ready, action in steps:
            chrome.wait_for(ready)
            if action:
                chrome.eval(action)
        time.sleep(0.7)  # let transitions and scrolling finish
        path = out / f"{name}.png"
        path.write_bytes(base64.b64decode(chrome.call("Page.captureScreenshot", format="png")["data"]))
        if magick := shutil.which("magick"):
            subprocess.run([magick, path, "-strip", "+dither", "-colors", "256", f"PNG8:{path}"], check=True)
        print(path)


def main() -> None:
    if CHROME is None:
        sys.exit("no Chrome/Chromium installed")
    out = Path(sys.argv[1]) if len(sys.argv) > 1 else ROOT / "docs" / "images"
    out.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:  # Chrome may still be writing its profile
        data = Path(tmp) / "data"
        seed = [sys.executable, str(ROOT / "deploy" / "demo_seed.py"), str(data)]
        env = {**os.environ, "PYTHONPATH": str(ROOT / "src")}
        subprocess.run(seed, env=env, check=True)
        subprocess.run([*seed, "--more"], env=env)  # exits 1 with a message when it worked
        db = WebDB(data / "web.db", load_box(data))
        password = secrets.token_urlsafe(16)
        accounts.create(db, "anna", password)
        server = make_server(App(db, data, worker=Worker(db, data)), "127.0.0.1", 0)  # the worker is not started: no job runs
        threading.Thread(target=server.serve_forever, daemon=True).start()
        base = f"http://127.0.0.1:{server.server_address[1]}"
        project = db.get_project_by_slug("demo")["id"]
        pr = db.one("SELECT id FROM outbox WHERE kind = 'pr_review' AND target_ref = '7'")["id"]
        with launch_chrome(Path(tmp) / "chrome") as chrome:
            chrome.call("Emulation.setScrollbarsHidden", hidden=True)
            chrome.call("Emulation.setEmulatedMedia", features=[{"name": "prefers-color-scheme", "value": "light"}])
            chrome.call("Page.enable")  # the next call does nothing without it
            chrome.call("Page.addScriptToEvaluateOnNewDocument", source="if (location.protocol === 'http:') localStorage.setItem('rrm-lang', 'en')")
            name, value = sign_in(base, password)
            chrome.call("Network.setCookie", name=name, value=value, url=base)
            take(chrome, base, out, {"project": project, "pr": pr})
        server.shutdown()


if __name__ == "__main__":
    main()
