"""The pull request review job, and what the author answers to a published review."""

from __future__ import annotations

import dataclasses
import json
import logging
from dataclasses import dataclass, field
from typing import Any

from .. import injection
from ..forges import ForgeUnsupported, format_review_markdown
from ..ingestors.submission_parser import extract_diff_files
from ..lenses import resolve_lenses
from ..models import ReviewFinding, ReviewRecord, Submission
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


@dataclass
class _Change:
    """What there is to review."""

    submission: Submission  # an incremental review sees only the changed files here
    files: list[str]  # of the whole change
    diff: str  # of the whole change
    mail: dict[str, Any] | None  # the message, when the patch came by mail instead of from the forge
    carried: list[dict[str, Any]] = field(default_factory=list)  # earlier findings on files that did not change since


@dataclass
class _Context:
    """What the memory says about the change besides its findings."""

    unconfirmed: list[ReviewFinding]
    reviewers: list[dict[str, Any]]
    issues: list[Any]
    issue_problems: list[Any]
    similar: list[Any]


def review_pr(run: JobRun) -> str:
    if run.superseded():
        raise JobSkipped("superseded by a newer push")
    cfg = connect.project_config(run.root, run.project)
    change = _fetch(run, TopicClassifier(cfg.topic_rules))
    if len(change.diff.encode()) > run.policy["max_diff_bytes"]:
        raise JobSkipped(f"diff larger than max_diff_bytes ({run.policy['max_diff_bytes']})")
    if run.policy["incremental_review"] and not run.job["payload"].get("full") and not change.mail:
        _leave_out_unchanged(run, change)
    if change.files and run.policy["skip_paths"] and all(matches_any(f, run.policy["skip_paths"]) for f in change.files):
        raise JobSkipped("every changed file matches policy.skip_paths")
    ci = _ci_results(run) if run.policy["ci_context"] and not change.mail else []
    with StoreBundle(cfg) as bundle:
        record, context = _review(run, bundle, change, _guidelines(run, change.files, ci))
    if run.superseded():  # the review is of an outdated head; the queued job will redo it
        raise JobSkipped("superseded by a newer push while reviewing")
    record, muted = _apply_policy(run, change, record)
    _queue(run, change, record, context, ci, muted)
    return ""


def _fetch(run: JobRun, classifier: TopicClassifier) -> _Change:
    mail = run.job["payload"].get("mail")
    if mail:
        files = extract_diff_files(mail["diff"])
        submission = Submission(submission_id=run.ref, source_kind="mail_patch", title=mail["subject"],
                                author_name=mail["name"], author_email=mail["from"], created_at=now_iso(),
                                diff_text=mail["diff"], description=mail["description"], files_changed=files,
                                topics=classifier.classify(paths=files, text=f"{mail['subject']}\n{mail['description']}", labels=[]))
    else:
        submission = connect.project_adapter(run.project).fetch_submission(run.ref, classifier)
    log.info("fetched PR %s: %r, %d files, %d diff bytes", run.ref, submission.title, len(submission.files_changed), len(submission.diff_text))
    return _Change(submission, list(submission.files_changed), submission.diff_text, mail)


def _leave_out_unchanged(run: JobRun, change: _Change) -> None:
    """Narrow the submission to the files that changed since the last review and carry over the findings on the others."""
    prev = run.db.one("SELECT detail_json FROM outbox WHERE project_id=? AND kind='pr_review' AND target_ref=? "
                      "AND status IN ('pending','approved','published') ORDER BY id DESC LIMIT 1", (run.project["id"], run.ref))
    plan = incremental.plan(json.loads(prev["detail_json"]) if prev else None, change.diff)
    if not plan:
        return
    changed, change.carried = plan
    if not changed:
        raise JobSkipped("no file changed since the last review")
    change.submission = dataclasses.replace(change.submission, diff_text=incremental.only(change.diff, changed),
                                            files_changed=[f for f in change.files if f in changed])


def _ci_results(run: JobRun) -> list[dict[str, str]]:
    try:
        return connect.project_adapter(run.project).fetch_ci(run.ref)
    except (NotImplementedError, ForgeUnsupported):
        pass
    except Exception as exc:  # CI is extra context; a flaky status API must not fail the review
        log.warning("CI results for %s unavailable: %s", run.ref, exc)
    return []


def _guidelines(run: JobRun, files: list[str], ci: list[dict[str, str]]) -> str:
    """The project's guidelines and whatever else the model should know about this change."""
    policy = run.policy
    analysis = run.db.one("SELECT results_json FROM analysis WHERE project_id = ? AND ref = ?", (run.project["id"], run.ref))
    failing = ", ".join(c["name"] for c in ci if c["state"] == "failure")
    return "\n\n".join(filter(None, (
        policy["review_guidelines"],
        sarif.prompt_text(json.loads(analysis["results_json"]), files) if analysis else "",
        SUGGESTION_RULE if policy["suggested_changes"] else "",
        path_guidelines(policy["path_rules"], files),
        f"These CI checks fail on this PR: {failing}. Take that into account." if failing else "",
    )))


def _review(run: JobRun, bundle: StoreBundle, change: _Change, guidelines: str) -> tuple[ReviewRecord, _Context]:
    project, policy, worker, submission = run.project, run.policy, run.worker, change.submission
    repo = repoctx.build(connect.project_adapter(project), run.ref, change.files, policy["repo_context_bytes"]) if policy["repo_context"] and not change.mail else ""
    lenses = resolve_lenses(policy["lenses"], load_skills(list(worker.skills_dirs)), policy["lens_preflight"]) if policy["lenses"] else None
    script = ScriptRun(worker.skills_cwd, {"TABA_REVIEW_MODE": "pull-request", "TABA_DIFF_BASE": submission.base_ref, "TABA_DIFF_HEAD": submission.head_ref,
                                           "RRM_PROJECT": project["slug"], "RRM_FORGE": project["forge"], "RRM_REF": str(run.ref)},
                       worker.skill_timeout, worker.preflight_timeout)
    common: dict[str, Any] = {"mode": policy["review_mode"], "window_days": policy["window_days"], "guidelines": guidelines,
                              "chunk": policy["chunk_large_diffs"], "context": repo}
    record = ReviewEngine(bundle, run.llm()).review(
        submission, **common, lenses=lenses, run=script,
        lens_clients={e.split(":", 1)[0]: run.llm(e.split(":", 1)[1].strip()) for e in policy["lens_models"]},
        synthesis_client=run.llm(policy["synthesis_model"]) if policy["synthesis_model"] else None,
        concurrency=worker.lens_concurrency, synthesis=policy["lens_synthesis"],
        thread_init=lambda: setattr(worker._job_log.local, "job_id", run.job["id"]))
    unconfirmed: list[ReviewFinding] = []
    if policy["second_model"]:
        second = ReviewEngine(bundle, run.llm(policy["second_model"])).review(submission, **common, persist=False)
        confirmed, unconfirmed, agreed = consensus.confirm(record, second)
        record = dataclasses.replace(record, findings=confirmed, verdict=agreed)
    issues = linked_issues(submission) if policy["pr_memory"] or policy["check_linked_issues"] else []
    return record, _Context(
        unconfirmed,
        reviewers=suggest_reviewers(bundle, submission, exclude=policy["ignore_authors"], limit=policy["suggest_reviewers"]) if policy["suggest_reviewers"] else [],
        issues=issues,
        issue_problems=check_linked_issues(bundle, submission, issues, required=policy["require_linked_issue"]) if policy["check_linked_issues"] else [],
        similar=similar_prs(bundle, submission, threshold=policy["duplicate_threshold"]) if policy["pr_memory"] else [])


def _apply_policy(run: JobRun, change: _Change, record: ReviewRecord) -> tuple[ReviewRecord, dict[str, int]]:
    """The review the project wants to see, and the patterns left out because admins keep dismissing them."""
    policy, kept = run.policy, filter_findings(run.policy, record.findings)
    muted: dict[str, int] = {}
    if policy["suppress_after_dismissals"]:
        past = [json.loads(r["detail_json"]) for r in run.db.q(
            "SELECT detail_json FROM outbox WHERE project_id=? AND kind='pr_review' AND detail_json LIKE '%\"dismissed\": [\"%' "
            "ORDER BY id DESC LIMIT 500", (run.project["id"],))]
        muted = dismissed_patterns(past, policy["suppress_after_dismissals"])
        kept = [f for f in kept if f.pattern_key not in muted]
    verdict = effective_verdict(policy, "approve" if record.findings and not kept else record.verdict)  # all of them were ignorable
    summary, reviewed = record.summary, len(change.submission.files_changed)
    if change.carried:
        kept = kept + [ReviewFinding(**{k: v for k, v in f.items() if k in _FINDING_FIELDS}) for f in change.carried]
        rank = {"approve": 0, "comment": 1, "request_changes": 2}
        verdict = effective_verdict(policy, max((verdict, "comment"), key=lambda v: rank.get(v, 1)))  # open findings keep it from approving
        summary = f"Incremental review of {reviewed} changed file(s); {len(change.carried)} earlier finding(s) on unchanged files carried over. {summary}"
    elif reviewed < len(change.files):
        summary = f"Incremental review of {reviewed} changed file(s). {summary}"
    return dataclasses.replace(record, verdict=verdict, findings=kept, summary=summary), muted


def _queue(run: JobRun, change: _Change, record: ReviewRecord, context: _Context, ci: list[dict[str, str]], muted: dict[str, int]) -> None:
    policy, submission, mail = run.policy, change.submission, change.mail
    problems = []
    if policy["patch_hygiene"]:
        problems = hygiene.check_diff(change.diff) if mail else hygiene.run(connect.project_adapter(run.project), run.ref, change.diff, policy)
    tripwires = injection.scan(submission.title, submission.description, injection.added_lines(submission.diff_text))
    notes = (memory_note(context.issues, context.similar) + reviewers_note(context.reviewers) + hygiene.note(problems) + hygiene.ci_note(ci)
             + hygiene.linked_note(context.issue_problems)
             + (f"\n\n_Left out because admins keep dismissing them: {', '.join(sorted(muted))}._" if muted else ""))
    run.queue(
        "pr_review", verdict=record.verdict, body=format_review_markdown(record) + notes, labels=pr_labels(policy["pr_label_rules"], change.files),
        title=submission.title, url=submission.url,
        detail={
            "review_id": record.review_id, "summary": record.summary, "model": record.model, "mode": record.mode, "notes": notes,
            "findings": [dataclasses.asdict(f) for f in record.findings], "dismissed": [],
            "unconfirmed": [dataclasses.asdict(f) for f in context.unconfirmed], "suppressed_patterns": muted,
            "inline": inline_comments(record.findings, submission.diff_text) if policy["inline_comments"] else [],
            "paths": change.files, "file_hashes": incremental.file_hashes(change.diff), "carried_over": len(change.carried),
            "mail": {k: mail[k] for k in ("from", "subject", "message_id")} if mail else None,
            "hygiene": problems, "ci": ci, "injection": tripwires,
            "linked_issues": context.issues, "linked_problems": context.issue_problems, "similar_prs": context.similar, "suggested_reviewers": context.reviewers},
        auto=(should_auto_publish(policy, "pr_review", verdict=record.verdict, findings=len(record.findings), paths=change.files)
              and not tripwires and not context.unconfirmed))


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
