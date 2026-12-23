"""Command-line client for a running server: list the queue, show, approve or drop items with an API token."""
from __future__ import annotations

import json
import os
import urllib.error
import urllib.request
from typing import Any


def call(url: str, token: str, method: str, path: str, body: Any = None) -> Any:
    if not token:
        raise ValueError("set --token or $RRM_TOKEN (create one under Account → API tokens)")
    req = urllib.request.Request(url.rstrip("/") + path, method=method, data=json.dumps(body).encode() if body is not None else None,
                                 headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return json.loads(resp.read() or b"{}")
    except urllib.error.HTTPError as exc:
        try:
            msg = json.loads(exc.read()).get("error", "")
        except (ValueError, AttributeError):
            msg = ""
        raise ValueError(f"{method} {path}: HTTP {exc.code} {msg}".strip()) from None
    except urllib.error.URLError as exc:
        raise ValueError(f"cannot reach {url}: {exc.reason}") from None


def run(args: Any) -> str:
    url, token = args.url or os.environ.get("RRM_URL", "http://127.0.0.1:8080"), args.token or os.environ.get("RRM_TOKEN", "")
    if args.web_cmd == "queue":
        items = call(url, token, "GET", f"/api/outbox?status={args.status}&limit=100")["items"]
        return "\n".join(f"{i['id']}\t{i['project_slug']}\t{i['kind']}\t{i['target_ref']}\t{i.get('verdict') or '-'}\t{i.get('title') or ''}" for i in items) or "(empty)"
    if args.web_cmd == "show":
        return json.dumps(call(url, token, "GET", f"/api/outbox/{args.id}"), indent=1)
    out = call(url, token, "POST", f"/api/outbox/{args.id}/{args.web_cmd}", {})
    return f"#{args.id}: {out['status']}"
