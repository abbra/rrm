"""Fill an empty data dir with a demo project, a few queue items and webhook history (no forge or LLM needed).

Usage: python deploy/demo_seed.py DATA_DIR [--history-only | --more]   (then: rrm --data-dir DATA_DIR web serve ...)
--history-only adds just the already-decided items to a data dir that already has the demo project.
--more adds jobs, events, deliveries, audit entries and more queue items (for looking at long lists).
"""
import secrets
import sys
from dataclasses import asdict
from pathlib import Path

from rrm.models import ReviewFinding, ReviewRecord, Submission
from rrm.storage.sync import StoreBundle
from rrm.web import jobs, outbox
from rrm.web.db import WebDB
from rrm.web.secretbox import load_box
from rrm.web.connect import project_config

root = Path(sys.argv[1])
root.mkdir(parents=True, exist_ok=True)
db = WebDB(root / "web.db", load_box(root))
history_only = "--history-only" in sys.argv
more_only = "--more" in sys.argv

PAGER_DIFF = """\
diff --git a/widgets/pager.py b/widgets/pager.py
--- a/widgets/pager.py
+++ b/widgets/pager.py
@@ -12,9 +12,11 @@ class Pager:
         self.total = total
         self.size = size
 
     def last_page(self):
-        return self.total // self.size
+        return (self.total - 1) // self.size
 
     def page(self, number):
+        if number > self.last_page():
+            raise IndexError(number)
         start = number * self.size
         return self.items[start:start + self.size]
"""


def pager_review(pid: int) -> dict:
    """Store a review with two findings and its diff in the project's memory; returns the queue item's detail."""
    sub = Submission("demo-pr-7", "github_pr", "Fix off-by-one in pager", "sam", "sam@example.org", "2026-01-01T00:00:00+00:00",
                     PAGER_DIFF, files_changed=["widgets/pager.py"])
    findings = [ReviewFinding(f"demo-finding-{line}", sub.submission_id, "demo-review-7", severity, category, category, "widgets/pager.py", line, message, suggestion)
                for severity, category, line, message, suggestion in [
                    ("high", "correctness", 16, "When total is 0, last_page() returns -1, so page(0) raises IndexError instead of returning an empty page.",
                     "Return max(0, (self.total - 1) // self.size)."),
                    ("medium", "testing", 19, "No test covers a total of 0, or a total that is an exact multiple of the page size.",
                     "Add tests for totals of 0, size and size + 1.")]]
    review = ReviewRecord("demo-review-7", sub.submission_id, sub.created_at, "demo", "context",
                          "The boundary fix is right, but an empty list now fails. One case to handle and one test to add.", "request_changes", findings)
    with StoreBundle(project_config(root, db.get_project(pid))) as bundle:
        bundle.reviews.save_review(sub, review)
    return {"summary": review.summary, "review_id": review.review_id, "findings": [asdict(f) for f in findings]}


def history(pid: int) -> None:
    """Decided items so the dashboard's "How results are treated" table has data: (kind, verdict, ref, how it ended)."""
    plan = [("issue_triage", "duplicate", "31", "published"), ("issue_triage", "duplicate", "32", "published"),
            ("issue_triage", "duplicate", "33", "edited"), ("issue_triage", "duplicate", "34", "dropped"),
            ("issue_triage", "new", "35", "published"), ("issue_triage", "new", "36", "auto"),
            ("issue_triage", "new", "37", "dropped"), ("pr_review", "approve", "3", "published"),
            ("pr_review", "approve", "4", "auto"), ("pr_review", "request_changes", "5", "edited"),
            ("pr_review", "request_changes", "6", "dropped")]
    for kind, verdict, ref, how in plan:
        item = outbox.add(db, pid, None, kind, ref, title=f"Sample {kind.replace('_', ' ')} #{ref}", verdict=verdict,
                          confidence=0.8, body=f"Sample {verdict} result for #{ref}.", detail={"summary": "seeded history"})
        if how == "dropped":
            item.drop("demo")
            continue
        if how == "edited":
            item.revise(lambda row: {"body": row["body"] + " Edited."})
        approved = item.approve_by_policy() if how == "auto" else item.approve("demo", db.get_project(pid)["policy"])
        approved.claim().published({"dry_run": True, "done": []})


def more(pid: int) -> None:
    """Long lists: finished and failed jobs, events, deliveries of every outcome, audit lines and pending queue items."""
    runs = [("review_pr", "8", "done", ""), ("review_pr", "9", "done", ""), ("triage_issue", "44", "done", ""),
            ("review_pr", "10", "failed", "LLM call failed: HTTP 503 from the provider after 3 attempts"),
            ("triage_issue", "45", "failed", "forge returned 404 for issues/45 (deleted?)"),
            ("review_pr", "11", "done", ""), ("triage_issue", "46", "queued", ""), ("review_pr", "12", "queued", "")]
    for kind, ref, status, err in runs:
        jid = jobs.enqueue(db, pid, kind, ref, {"seeded": True})
        db.x("UPDATE jobs SET status = ?, error = ?, attempts = ?, started_at = created_at, finished_at = CASE WHEN ? IN ('done','failed') THEN created_at ELSE '' END, run_after = ? WHERE id = ?",
             (status, err, 3 if status == "failed" else 1 if status == "done" else 0, status, "9999-01-01T00:00:00+00:00" if status == "queued" else "2000-01-01T00:00:00+00:00", jid))
        if status != "queued":
            db.add_job_log(jid, "error" if err else "info", err or f"reviewed {ref}")
    outcomes = [("pull_request", "queued", 200, ""), ("issues", "queued", 200, ""), ("issue_comment", "ignored", 200, "event not handled"),
                ("push", "ignored", 200, "event not handled"), ("pull_request", "rejected", 401, "bad signature"),
                ("pull_request", "duplicate", 200, "delivery already processed"), ("ping", "ignored", 200, ""),
                ("pull_request", "rejected", 403, "project is disabled"), ("issues", "queued", 200, ""), ("pull_request", "failed", 500, "internal error")]
    for n, (ev, out, http, why) in enumerate(outcomes, 10):
        db.log_delivery(pid, f"demo-{n}", ev, out, http, why, f"203.0.113.{n}", 900 + n * 37)
        if out in ("queued", "ignored"):
            db.record_event(pid, f"demo-{n}", ev, "opened", str(n), "processed" if out == "queued" else "ignored", why)
    for who, action, detail in [("demo", "login", "from 127.0.0.1"), ("demo", "project_update", "demo"), ("demo", "user_create", "testuser (approver)"),
                                ("demo", "team_create", "Core"), ("demo", "channel_create", "slack-reviews (slack)"),
                                ("demo", "outbox_approve", "#3 pr_review acme/widgets#7"), ("demo", "outbox_drop", "#5 issue_triage acme/widgets#43 (not useful)"),
                                ("system", "cleanup", "removed 12 deliveries, 3 jobs"), ("demo", "token_create", "ci-script")]:
        db.audit(who, action, detail)
    for ref, title, verdict, conf in [("13", "Replace deprecated render() call", "approve", 0.86), ("14", "Add retry to webhook sender", "request_changes", 0.74),
                                      ("47", "Typo in README", "new", 0.55), ("48", "Widget list is empty after upgrade", "duplicate", 0.93)]:
        kind = "pr_review" if verdict in ("approve", "request_changes") else "issue_triage"
        db.add_outbox(pid, None, kind, ref, title=title, url=f"https://github.com/acme/widgets/{'pull' if kind == 'pr_review' else 'issues'}/{ref}",
                      verdict=verdict, confidence=conf, body=f"Seeded {verdict} result for #{ref}.", detail={"summary": title})


if more_only:
    more(db.get_project_by_slug("demo")["id"])
    sys.exit("added jobs, deliveries, audit lines and queue items")
if history_only:
    history(db.get_project_by_slug("demo")["id"])
    sys.exit(f"added {11} decided items")
if db.list_projects():
    sys.exit("data dir already has projects; refusing to seed")
pid = db.save_project({"slug": "demo", "name": "Demo project", "forge": "github", "repo": "acme/widgets",
                       "webhook_secret": secrets.token_hex(16)})
core = db.save_team({"name": "Core", "max_projects": 3, "daily_llm_tokens": 200000})
db.save_team({"name": "Docs", "max_projects": 1})
db.save_preset({"name": "Thorough", "description": "Three lenses, a strong model for security, cheap merge", "llm": {"provider": "anthropic", "model": "claude-sonnet-4"},
                "policy": {"lenses": ["security", "tests", "correctness"], "lens_models": ["security: claude-opus-4", "tests: claude-haiku-4"],
                          "synthesis_model": "claude-haiku-4", "llm_price_in": 3, "llm_price_out": 15, "llm_prices": ["claude-opus-4: 15 75", "claude-haiku-4: 0.8 4"]}})
db.save_preset({"name": "Local", "description": "Ollama on this machine, free", "llm": {"provider": "ollama", "model": "llama3:8b", "base_url": "http://127.0.0.1:11434"},
                "policy": {"lenses": [], "llm_price_in": 0, "llm_price_out": 0}})
db.save_project({"team_id": core}, pid)
db.save_channel({"name": "slack-reviews", "kind": "slack", "target": "https://hooks.slack.com/services/demo", "secret": "",
                 "events": ["outbox_pending", "escalated"], "project_id": None, "enabled": True})
db.save_channel({"name": "jira-ops", "kind": "jira", "target": "https://example.atlassian.net/OPS", "secret": f"demo@example.org:{secrets.token_hex(16)}",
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
              body="**Review summary**\n\nThe fix is right, but `page(0)` now fails when `total == 0`. Please add a test.",
              detail=pager_review(pid))
for n, (ev, out) in enumerate([("pull_request", "queued"), ("issues", "queued"), ("ping", "ignored"), ("push", "ignored")], 1):
    db.log_delivery(pid, f"demo-{n}", ev, out, 200, "", "127.0.0.1", 100)
history(pid)
print("seeded project 'demo' with 3 pending queue items")
