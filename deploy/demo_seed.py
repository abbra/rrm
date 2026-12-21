"""Fill an empty data dir with a demo project, a few queue items and webhook history (no forge or LLM needed).

Usage: python deploy/demo_seed.py DATA_DIR [--history-only]   (then: rrm --data-dir DATA_DIR web serve ...)
--history-only adds just the already-decided items to a data dir that already has the demo project.
"""
import sys
from pathlib import Path

from rrm.web.db import WebDB
from rrm.web.secretbox import load_box

root = Path(sys.argv[1])
root.mkdir(parents=True, exist_ok=True)
db = WebDB(root / "web.db", load_box(root))
history_only = "--history-only" in sys.argv


def history(pid: int) -> None:
    """Decided items so the dashboard's "How results are treated" table has data: (kind, verdict, ref, how it ended)."""
    plan = [("issue_triage", "duplicate", "31", "published"), ("issue_triage", "duplicate", "32", "published"),
            ("issue_triage", "duplicate", "33", "edited"), ("issue_triage", "duplicate", "34", "dropped"),
            ("issue_triage", "new", "35", "published"), ("issue_triage", "new", "36", "auto"),
            ("issue_triage", "new", "37", "dropped"), ("pr_review", "approve", "3", "published"),
            ("pr_review", "approve", "4", "auto"), ("pr_review", "request_changes", "5", "edited"),
            ("pr_review", "request_changes", "6", "dropped")]
    for kind, verdict, ref, how in plan:
        oid = db.add_outbox(pid, None, kind, ref, title=f"Sample {kind.replace('_', ' ')} #{ref}", verdict=verdict,
                            confidence=0.8, body=f"Sample {verdict} result for #{ref}.", detail={"summary": "seeded history"})
        db.decide_outbox(oid, "dropped" if how == "dropped" else "approved", "bot" if how == "auto" else "demo", auto=how == "auto")
        if how != "dropped":
            db.finish_outbox(oid, result={"dry_run": True, "done": []})
        if how == "edited":
            db.x("UPDATE outbox SET edited = 1 WHERE id = ?", (oid,))


if history_only:
    history(db.get_project_by_slug("demo")["id"])
    sys.exit(f"added {11} decided items")
if db.list_projects():
    sys.exit("data dir already has projects; refusing to seed")
pid = db.save_project({"slug": "demo", "name": "Demo project", "forge": "github", "repo": "acme/widgets",
                       "webhook_secret": "demo-webhook-secret-123456"})
core = db.save_team({"name": "Core", "max_projects": 3, "daily_llm_tokens": 200000})
db.save_team({"name": "Docs", "max_projects": 1})
db.save_project({"team_id": core}, pid)
db.save_channel({"name": "slack-reviews", "kind": "slack", "target": "https://hooks.slack.com/services/T000/B000/demo", "secret": "",
                 "events": ["outbox_pending", "escalated"], "project_id": None, "enabled": True})
db.save_channel({"name": "jira-ops", "kind": "jira", "target": "https://example.atlassian.net/OPS", "secret": "demo@example.org:demo-token",
                 "events": ["sla_breach", "job_failed"], "project_id": pid, "enabled": True})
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
history(pid)
print("seeded project 'demo' with 3 pending queue items")
