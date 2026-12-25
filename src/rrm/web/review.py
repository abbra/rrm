"""The pull request review job, and what the author answers to a published review."""

from __future__ import annotations

import dataclasses
import json
import logging
from typing import Any

from .. import injection
from ..forges import ForgeUnsupported, format_review_markdown
from ..ingestors.submission_parser import extract_diff_files
from ..lenses import resolve_lenses
from ..models import ReviewFinding, Submission
from ..reviewer import ReviewEngine
from ..skills import ScriptRun, load_skills
from ..storage.sync import StoreBundle
from ..topics import TopicClassifier
from . import connect, consensus, hygiene, incremental, replies, repoctx, sarif
from .db import now_iso
from .inline import inline_comments
from .jobrun import JobRun, JobSkipped
from .policy import dismissed_patterns, effective_verdict, filter_findings, matches_any, path_guidelines, pr_labels, should_auto_publish
from .routing import check_linked_issues, linked_issues, memory_note, reviewers_note, similar_prs, suggest_reviewers

log = logging.getLogger("rrm.web.worker")

SUGGESTION_RULE = ("When the fix is to replace exactly the one line a finding points at (`line`), end that finding's `suggestion` with a fenced block "
                   "```suggestion\n<the complete new text of that line, same indentation>\n``` and use it only then.")
_FINDING_FIELDS = {f.name for f in dataclasses.fields(ReviewFinding)}


def review_pr(run: JobRun) -> str:
    project, policy = run.project, run.policy
    if run.superseded():
        raise JobSkipped("superseded by a newer push")
    cfg = connect.project_config(run.root, project)
    classifier = TopicClassifier(cfg.topic_rules)
    mail_in = run.job["payload"].get("mail")
    if mail_in:
        files = extract_diff_files(mail_in["diff"])
        text = f"{mail_in['subject']}\n{mail_in['description']}"
        submission = Submission(submission_id=run.ref, source_kind="mail_patch", title=mail_in["subject"],
                                author_name=mail_in["name"], author_email=mail_in["from"], created_at=now_iso(),
                                diff_text=mail_in["diff"], description=mail_in["description"], files_changed=files,
                                topics=classifier.classify(paths=files, text=text, labels=[]))
    else:
        submission = connect.project_adapter(project).fetch_submission(run.ref, classifier)
    log.info("fetched PR %s: %r, %d files, %d diff bytes", run.ref, submission.title,
             len(submission.files_changed), len(submission.diff_text))
    if len(submission.diff_text.encode()) > policy["max_diff_bytes"]:
        raise JobSkipped(f"diff larger than max_diff_bytes ({policy['max_diff_bytes']})")
    files = list(submission.files_changed)
    carried: list[dict[str, Any]] = []
    full_diff = submission.diff_text
    file_hashes = incremental.file_hashes(submission.diff_text)
    if policy["incremental_review"] and not run.job["payload"].get("full") and not mail_in:
        prev = run.db.one("SELECT detail_json FROM outbox WHERE project_id=? AND kind='pr_review' AND target_ref=? "
                           "AND status IN ('pending','approved','published') ORDER BY id DESC LIMIT 1", (project["id"], run.ref))
        plan = incremental.plan(json.loads(prev["detail_json"]) if prev else None, submission.diff_text)
        if plan:
            changed, carried = plan
            if not changed:
                raise JobSkipped("no file changed since the last review")
            submission = dataclasses.replace(submission, diff_text=incremental.only(submission.diff_text, changed),
                                             files_changed=[f for f in files if f in changed])
    if files and policy["skip_paths"] and all(matches_any(f, policy["skip_paths"]) for f in files):
        raise JobSkipped("every changed file matches policy.skip_paths")
    ci: list[dict[str, str]] = []
    guidelines = policy["review_guidelines"]
    analysis = run.db.one("SELECT results_json FROM analysis WHERE project_id = ? AND ref = ?", (project["id"], run.ref))
    found = sarif.prompt_text(json.loads(analysis["results_json"]), files) if analysis else ""
    if found:
        guidelines = (guidelines + "\n\n" if guidelines else "") + found
    if policy["suggested_changes"]:
        guidelines = (guidelines + "\n\n" if guidelines else "") + SUGGESTION_RULE
    scoped = path_guidelines(policy["path_rules"], files)
    if scoped:
        guidelines = (guidelines + "\n\n" if guidelines else "") + scoped
    if policy["ci_context"] and not mail_in:
        try:
            ci = connect.project_adapter(project).fetch_ci(run.ref)
        except (NotImplementedError, ForgeUnsupported):
            pass
        except Exception as exc:  # CI is extra context; a flaky status API must not fail the review
            log.warning("CI results for %s unavailable: %s", run.ref, exc)
        failing = [c["name"] for c in ci if c["state"] == "failure"]
        if failing:
            guidelines = (guidelines + "\n\n" if guidelines else "") + "These CI checks fail on this PR: " + ", ".join(failing) + ". Take that into account."
    context = repoctx.build(connect.project_adapter(project), run.ref, files, policy["repo_context_bytes"]) if policy["repo_context"] and not mail_in else ""
    lenses = resolve_lenses(policy["lenses"], load_skills(list(run.worker.skills_dirs)), policy["lens_preflight"]) if policy["lenses"] else None
    script = ScriptRun(run.worker.skills_cwd, {"TABA_REVIEW_MODE": "pull-request", "TABA_DIFF_BASE": submission.base_ref, "TABA_DIFF_HEAD": submission.head_ref,
                                      "RRM_PROJECT": project["slug"], "RRM_FORGE": project["forge"], "RRM_REF": str(run.ref)},
                    run.worker.skill_timeout, run.worker.preflight_timeout)
    with StoreBundle(cfg) as bundle:
        record = ReviewEngine(bundle, run.llm()).review(
            submission, mode=policy["review_mode"], window_days=policy["window_days"],
            guidelines=guidelines, chunk=policy["chunk_large_diffs"], context=context, lenses=lenses, run=script,
            lens_clients={e.split(":", 1)[0]: run.llm(e.split(":", 1)[1].strip()) for e in policy["lens_models"]},
            synthesis_client=run.llm(policy["synthesis_model"]) if policy["synthesis_model"] else None,
            concurrency=run.worker.lens_concurrency, synthesis=policy["lens_synthesis"],
            thread_init=lambda: setattr(run.worker._job_log.local, "job_id", run.job["id"]))
        unconfirmed: list[ReviewFinding] = []
        if policy["second_model"]:
            second = ReviewEngine(bundle, run.llm(policy["second_model"])).review(
                submission, mode=policy["review_mode"], window_days=policy["window_days"], persist=False,
                guidelines=guidelines, chunk=policy["chunk_large_diffs"], context=context)
            confirmed, unconfirmed, agreed = consensus.confirm(record, second)
            record = dataclasses.replace(record, findings=confirmed, verdict=agreed)
        suggested = (suggest_reviewers(bundle, submission, exclude=policy["ignore_authors"], limit=policy["suggest_reviewers"])
                     if policy["suggest_reviewers"] else [])
        issues = linked_issues(submission) if policy["pr_memory"] or policy["check_linked_issues"] else []
        link_problems = (check_linked_issues(bundle, submission, issues, required=policy["require_linked_issue"])
                         if policy["check_linked_issues"] else [])
        related = similar_prs(bundle, submission, threshold=policy["duplicate_threshold"]) if policy["pr_memory"] else []
    if run.superseded():  # the review is of an outdated head; the queued job will redo it
        raise JobSkipped("superseded by a newer push while reviewing")
    kept = filter_findings(policy, record.findings)
    muted: dict[str, int] = {}
    if policy["suppress_after_dismissals"]:
        past = [json.loads(r["detail_json"]) for r in run.db.q(
            "SELECT detail_json FROM outbox WHERE project_id=? AND kind='pr_review' AND detail_json LIKE '%\"dismissed\": [\"%' "
            "ORDER BY id DESC LIMIT 500", (project["id"],))]
        muted = dismissed_patterns(past, policy["suppress_after_dismissals"])
        kept = [f for f in kept if f.pattern_key not in muted]
    verdict = effective_verdict(policy, "approve" if record.findings and not kept else record.verdict)  # all of them were ignorable
    summary = record.summary
    if carried:
        kept = kept + [ReviewFinding(**{k: v for k, v in f.items() if k in _FINDING_FIELDS}) for f in carried]
        rank = {"approve": 0, "comment": 1, "request_changes": 2}
        verdict = effective_verdict(policy, max((verdict, "comment"), key=lambda v: rank.get(v, 1)))  # open findings keep it from approving
        summary = f"Incremental review of {len(submission.files_changed)} changed file(s); {len(carried)} earlier finding(s) on unchanged files carried over. {summary}"
    elif len(submission.files_changed) < len(files):
        summary = f"Incremental review of {len(submission.files_changed)} changed file(s). {summary}"
    record = dataclasses.replace(record, verdict=verdict, findings=kept, summary=summary)
    problems = ((hygiene.check_diff(full_diff) if mail_in else hygiene.run(connect.project_adapter(project), run.ref, full_diff, policy))
                if policy["patch_hygiene"] else [])
    tripwires = injection.scan(submission.title, submission.description, injection.added_lines(submission.diff_text))
    notes = (memory_note(issues, related) + reviewers_note(suggested) + hygiene.note(problems) + hygiene.ci_note(ci) + hygiene.linked_note(link_problems)
             + (f"\n\n_Left out because admins keep dismissing them: {', '.join(sorted(muted))}._" if muted else ""))
    run.queue("pr_review", verdict=verdict, body=format_review_markdown(record) + notes, labels=pr_labels(policy["pr_label_rules"], files),
        title=submission.title, url=submission.url,
        detail={"review_id": record.review_id, "summary": record.summary, "file_hashes": file_hashes, "carried_over": len(carried),
                "findings": [dataclasses.asdict(f) for f in record.findings], "inline": inline_comments(record.findings, submission.diff_text) if policy["inline_comments"] else [],
                "model": record.model, "mode": record.mode, "notes": notes, "dismissed": [],
                "mail": {k: mail_in[k] for k in ("from", "subject", "message_id")} if mail_in else None, "hygiene": problems, "ci": ci, "suppressed_patterns": muted, "unconfirmed": [dataclasses.asdict(f) for f in unconfirmed], "paths": files, "linked_problems": link_problems, "suggested_reviewers": suggested, "linked_issues": issues, "similar_prs": related, "injection": tripwires},
        auto=should_auto_publish(policy, "pr_review", verdict=verdict, findings=len(record.findings), paths=files) and not tripwires and not unconfirmed,
    )
    return ""


def comment_reply(run: JobRun) -> str:
    """The PR author said "fixed" or "won't fix": mark the findings of the last published review in the memory."""
    outcome = replies.classify((run.job["payload"] or {}).get("text", ""))
    last = run.db.one("SELECT detail_json FROM outbox WHERE project_id=? AND kind='pr_review' AND target_ref=? AND status='published' ORDER BY id DESC LIMIT 1",
                      (run.project["id"], run.ref))
    if not outcome or not last:
        raise JobSkipped("no published review of this PR to attach the reply to")
    detail = json.loads(last["detail_json"] or "{}")
    ids = [f["finding_id"] for f in detail.get("findings", []) if f["finding_id"] not in detail.get("dismissed", [])]
    with StoreBundle(connect.project_config(run.root, run.project)) as bundle:
        for fid in ids:
            bundle.reviews.set_finding_status(fid, outcome)
    run.db.audit("webhook", f"reply_{outcome}", f"{run.project['slug']} #{run.ref} {len(ids)} findings")
    return ""
