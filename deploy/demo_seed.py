"""Fill an empty data dir with a demo project, a few queue items and webhook history (no forge or LLM needed).

Usage: python deploy/demo_seed.py DATA_DIR   (then: rrm --data-dir DATA_DIR web serve ...)
"""
import sys
from pathlib import Path

from rrm.web.db import WebDB
from rrm.web.secretbox import load_box

root = Path(sys.argv[1])
root.mkdir(parents=True, exist_ok=True)
db = WebDB(root / "web.db", load_box(root))
if db.list_projects():
    sys.exit("data dir already has projects; refusing to seed")
pid = db.save_project({"slug": "demo", "name": "Demo project", "forge": "github", "repo": "acme/widgets",
                       "webhook_secret": "demo-webhook-secret-123456"})
db.add_outbox(pid, None, "issue_triage", "42", title="Crash when saving empty widget", url="https://github.com/acme/widgets/issues/42",
              verdict="duplicate", confidence=0.91, body="This looks like a duplicate of #17.\n\nClosing in favour of it.",
              labels=["duplicate"], close=True, duplicate_of="17",
              detail={"summary": "New issue: Crash when saving empty widget", "reasoning": "Lexical similarity 0.91 with #17.",
                      "candidates": [{"external_id": "17", "title": "Saving an empty widget crashes", "similarity": 0.91, "status": "open", "url": ""},
                                     {"external_id": "9", "title": "Widget export is slow", "similarity": 0.21, "status": "closed", "url": ""}]})
db.add_outbox(pid, None, "issue_triage", "43", title="Add dark mode", url="https://github.com/acme/widgets/issues/43",
              verdict="new", confidence=0.4, body="Thanks! Labelled for triage.", labels=["topic:ui", "enhancement"],
              detail={"summary": "New issue: Add dark mode", "reasoning": "No similar issues.", "candidates": []})
db.add_outbox(pid, None, "pr_review", "7", title="Fix off-by-one in pager", url="https://github.com/acme/widgets/pull/7",
              verdict="request_changes", confidence=0.7,
              body="**Review summary**\n\nThe fix is right, but `last_page()` still overflows when `total == 0`. Please add a test.",
              detail={"summary": "Pager fix with one remaining edge case"})
for n, (ev, out) in enumerate([("pull_request", "queued"), ("issues", "queued"), ("ping", "ignored"), ("push", "ignored")], 1):
    db.log_delivery(pid, f"demo-{n}", ev, out, 200, "", "127.0.0.1", 100)
print("seeded project 'demo' with 3 pending queue items")
