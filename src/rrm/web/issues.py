"""The jobs about issues: triage a new one, take in a change, copy all of them into the memory."""

from __future__ import annotations

import dataclasses
import logging
from typing import Any

from .. import injection
from ..models import ForumItem
from ..storage.sync import StoreBundle
from ..topics import TopicClassifier
from . import connect, followups
from .jobrun import JobRun, JobSkipped
from .policy import should_auto_publish
from .routing import issue_prs_note, prs_for_issue
from .triage import issue_to_forum_item, looks_like_spam, priority_label, triage_comment, triage_issue

log = logging.getLogger("rrm.web.worker")


def _issue_from_job(run: JobRun, classifier: TopicClassifier) -> ForumItem:
    issue = run.job["payload"].get("issue")
    if issue:
        topics = classifier.classify(text=f"{issue['title']}\n{issue['body']}", labels=issue["labels"])
        return issue_to_forum_item(connect.issue_view(run.project)["forge"], issue, topics)
    return connect.issue_adapter(run.project).fetch_issue(run.ref, classifier)


def _history_labels(bundle: StoreBundle, item: Any) -> list[str]:
    """Topic labels from the author's track record, only when the issue's own text matched no topic."""
    if set(item.topics) - {"general"}:  # "general" is the classifier's no-match fallback
        return []
    profile = bundle.contributors.get_profile(item.author)
    return [f"topic:{t}" for t in (profile.expertise_topics[:2] if profile else [])]


def _other_projects_issues(run: JobRun, item: ForumItem) -> list[ForumItem]:
    """Similar issues of the projects named in policy.cross_project_duplicates, with ids rewritten to `slug#N`."""
    out: list[ForumItem] = []
    for slug in run.policy["cross_project_duplicates"]:
        other = run.db.one("SELECT id FROM projects WHERE slug=?", (slug,))
        if not other or other["id"] == run.project["id"]:
            continue
        try:
            with StoreBundle(connect.project_config(run.root, run.db.get_project(other["id"]))) as b:
                found = b.fanout_search("forums", f"{item.title} {item.body[:500]}", limit=10)
        except Exception as exc:  # another project's store must not stop this triage
            log.warning("cross-project search in %s failed: %s", slug, exc)
            continue
        out += [dataclasses.replace(f, external_id=f"{slug}#{f.external_id}") for f in found if f.source_kind.endswith("_issue")]
    return out


def ingest_issue(run: JobRun) -> str:
    cfg = connect.project_config(run.root, run.project)
    item = _issue_from_job(run, TopicClassifier(cfg.topic_rules))
    with StoreBundle(cfg) as bundle:
        bundle.forums.upsert_many([item])
    out = followups.release_needinfo(run.db, run.project, item)
    followups.retire(run.db, run.project, item)
    return out


def triage(run: JobRun) -> str:
    project, policy = run.project, run.policy
    cfg = connect.project_config(run.root, project)
    item = _issue_from_job(run, TopicClassifier(cfg.topic_rules))
    if item.status == "closed":
        raise JobSkipped("issue already closed")
    why_spam = looks_like_spam(item) if policy["spam_action"] != "off" else ""
    if why_spam:
        close = policy["spam_action"] == "close"
        run.queue("issue_triage", verdict="spam", body="", title=item.title, url=item.url,
                  labels=[policy["spam_label"]], close=close, detail={"summary": f"Looks like spam: {why_spam}"}, auto=False)
        return ""
    with StoreBundle(cfg) as bundle:
        res = triage_issue(bundle, run.llm(), item, threshold=policy["duplicate_threshold"],
                           use_topic_labels=policy["triage_labels"], vocabulary=policy["label_vocabulary"],
                           check_missing=policy["ask_missing_info"], extra=_other_projects_issues(run, item))
        bundle.forums.upsert_many([item])  # remember it only after matching so it cannot match itself
        history = _history_labels(bundle, item) if policy["labels_from_history"] else []
        related_prs = prs_for_issue(bundle, item, threshold=policy["duplicate_threshold"]) if policy["link_prs_to_issues"] else []
    pr_note = issue_prs_note(related_prs)
    dup_title = next((c["title"] for c in res.candidates if c["external_id"] == res.duplicate_of), "")
    labels: list[str] = list(res.suggested_labels) if policy["triage_labels"] else []
    labels += [x for x in history if x not in labels]
    prio = priority_label(policy["priority_rules"], item)
    if prio and prio not in labels:
        labels.append(prio)
    tripwires = injection.scan(item.title, item.body)
    close = ask = False
    if res.is_duplicate:
        body = triage_comment(res, dup_title) + pr_note
        if policy["duplicate_action"] in ("comment_label", "comment_close"):
            labels.insert(0, policy["duplicate_label"])
        close = policy["duplicate_action"] == "comment_close"
    elif policy["comment_on_non_duplicates"] or res.missing_info or res.technical_review:
        body = triage_comment(res, "") + pr_note
        if res.missing_info and policy["needs_info_label"]:
            labels.append(policy["needs_info_label"])
        ask = bool(res.missing_info and policy["needinfo_flag"] and connect.issue_view(project)["forge"] == "bugzilla" and item.author)
    elif labels or pr_note:
        body = pr_note.strip()
    else:
        raise JobSkipped("no duplicate found and no labels to apply")
    run.queue("issue_triage", verdict="duplicate" if res.is_duplicate else "ok",
        confidence=res.confidence, body=body, title=item.title, url=item.url, labels=labels, close=close,
        duplicate_of=res.duplicate_of if res.is_duplicate else "",
        detail={"summary": res.summary, "reasoning": res.reasoning, "technical_review": res.technical_review, "candidates": res.candidates,
                "suggested_labels": res.suggested_labels, "missing_info": res.missing_info, "injection": tripwires, "related_prs": related_prs,
                **({"needinfo": item.author} if ask else {})},
        auto=should_auto_publish(policy, "issue_triage", confidence=res.confidence, is_duplicate=res.is_duplicate)
             and not tripwires and not res.technical_review,
    )
    return ""


def sync_issues(run: JobRun) -> str:
    cfg = connect.project_config(run.root, run.project)
    items = connect.issue_adapter(run.project).fetch_issues(TopicClassifier(cfg.topic_rules), state="all", limit=200)
    with StoreBundle(cfg) as bundle:
        n = bundle.forums.upsert_many(items)
    return f"synced {n} issues into memory only; use Poll now to queue open ones for review"
