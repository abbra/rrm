"""Per-project policy: defaults, validation, and publish-mode decisions."""

from __future__ import annotations

import copy
import fnmatch
import re
from typing import Any

VERDICTS = ("approve", "comment", "request_changes")
SEVERITIES = ("info", "low", "medium", "high", "critical")  # ascending

DEFAULT_POLICY: dict[str, Any] = {
    "review_prs": True,
    "review_on_update": True,
    "triage_issues": True,
    "review_mode": "hybrid",
    "window_days": 30,
    "max_diff_bytes": 200_000,
    "skip_draft_prs": True,
    "ignore_authors": [],
    "ignore_labels": [],
    "suggest_reviewers": 0,  # 0: off; else name up to this many past contributors on matching topics in the review
    "path_rules": "",  # one rule per line, `glob: guideline`: extra reviewer instructions for PRs touching matching files
    "review_guidelines": "",  # free text added to the reviewer's prompt: house style, things to focus on
    "ignore_patterns": [],  # finding pattern keys (e.g. "missing-tests") that are never reported for this project
    "min_severity": "info",  # findings below this severity are dropped
    "chunk_large_diffs": True,  # review diffs larger than one prompt file by file instead of truncating them
    "review_commands": True,  # a maintainer comment `/rrm review` on a PR queues a fresh review
    "mail_reply_cc": [],  # extra recipients of review replies to patches received by e-mail (the mailing list)
    "assign_reviewers": False,  # when a review is published, also request the suggested reviewers (needs suggest_reviewers)
    "cross_project_duplicates": [],  # slugs of other projects whose issues also count as duplicate candidates
    "suppress_after_dismissals": 0,  # 0 = off; a pattern admins dismissed in this many reviews is left out of new ones
    "check_linked_issues": False,  # flag linked issues that are already closed or look unrelated to the PR
    "require_linked_issue": False,  # with check_linked_issues: also flag a PR that links no issue
    "ci_context": False,  # tell the model which CI checks fail and mention failing/pending checks in the review
    "patch_hygiene": False,  # note long/empty/fixup commit subjects, trailing whitespace and conflict markers
    "require_signoff": False,  # with patch_hygiene: every commit needs a Signed-off-by trailer
    "incremental_review": False,  # after a push, review only files whose diff changed and carry over earlier findings
    "inline_comments": True,  # attach findings to the changed lines when the forge supports it
    "pr_memory": True,  # note linked issues ("fixes #N") and similar earlier PRs in the review
    "skip_paths": [],  # globs: a PR whose changed files ALL match is not reviewed (docs-only, generated code...)
    "manual_paths": [],  # globs: a PR touching ANY matching file is never auto-published
    "publish": {"pr_review": "manual", "issue_triage": "manual"},
    # Conservative: the bot may comment or request changes, but never approve on its own.
    "allowed_verdicts": ["comment", "request_changes"],
    "auto_publish_verdicts": ["approve", "comment"],
    "duplicate_threshold": 0.6,
    "auto_publish_min_confidence": 0.9,
    "auto_close_min_confidence": 0.97,  # closing a duplicate automatically needs more certainty than commenting
    "daily_llm_calls": None,  # None: unlimited; else LLM calls per UTC day, then jobs wait for midnight
    "daily_llm_tokens": None,
    "sla_hours": 0,
    "digest": "off",  # off | daily | weekly: a summary of queue, decisions, SLA and cost sent to the digest channels
    "approvals_required": 1,  # distinct approvers needed before a pending result is published
    "close_approvals_required": 1,  # the same for results that close an issue (four-eyes); above 1 they are never auto-published
    "assign_to": [],  # usernames; a new pending result goes to the one with the fewest pending items
    "escalate_to": [],  # usernames; a result still pending after escalate_after_hours is handed to one of them
    "escalate_after_hours": 0,
    "track_replies": False,  # the PR author's "fixed" / "won't fix" comment updates the memory of the last review
    "link_prs_to_issues": False,  # a triaged issue gets a note naming reviewed PRs that say they fix it or resemble it
    "pr_label_rules": [],  # "label:glob|glob": a PR touching a matching file gets the label when its review is published
    "second_model": "",  # model name (same provider and key) that reviews again; only findings both agree on are kept
    "lenses": [],  # built-in lenses (correctness, security, tests, api-compat, performance, maintainability) or installed skills; each reviews the PR from its angle
    "lens_preflight": [],  # "skill: script [args]": a script of that skill runs before the lens's first model round and its output is given to the model as fact
    "lens_models": [],  # "lens: model": that lens runs on this model (same provider and key) instead of the project's
    "synthesis_model": "",  # model for the dedup and synthesis passes; empty: the project's
    "lens_synthesis": True,  # with lenses: also merge duplicate findings and write the summary with the model (two more calls)
    "suggested_changes": False,  # ask for one-click ```suggestion fixes on line comments (GitHub, GitLab; Forgejo shows them as code)
    "repo_context": False,  # also show the model the changed files as they are at the PR head (and likely test files)
    "repo_context_bytes": 24000,
    "llm_price_in": 0.0,
    "llm_price_out": 0.0,
    "llm_prices": [],  # "model: price_in price_out" per million tokens, for models that cost differently from the two prices above
    "daily_llm_cost": None,
    "auto_publish_max_findings": None,  # None: no limit; else PR reviews with more findings wait for a human
    "duplicate_action": "comment",
    "duplicate_label": "duplicate",
    "triage_labels": False,
    "label_vocabulary": [],  # non-empty: model-suggested labels must come from this list
    "ask_missing_info": False,  # ask reporters for what a bug report lacks
    "needs_info_label": "needs-info",
    "needinfo_flag": False,  # Bugzilla: also set the needinfo flag on the reporter when information is missing
    "labels_from_history": False,
    "comment_on_non_duplicates": False,
    "dry_run": False,
    "poll_minutes": 0,  # 0: rely on webhooks; else also list open PRs/issues this often (for servers the forge cannot reach)
    "sync_hours": 0,  # 0: only manual sync; else re-sync the issue memory this often (checked on the hourly tick)
    "triage_statuses": [],  # Bugzilla: polling triages only bugs in these statuses (e.g. NEW, UNCONFIRMED); empty: every open bug
    "triage_assignees": [],  # Bugzilla: only bugs assigned to one of these logins (the default owner means "unassigned"); empty: anyone
    "poll_batch": 10,  # most issues one poll queues for triage; the rest wait for the next poll (bounds model cost)
    "stale_days": 0,  # 0: never nudge; else propose a reminder on open issues idle this long
    "stale_message": "This issue has had no activity for {days} days. Is it still relevant? If so, please add an update; otherwise it may be closed.",
    "stale_label": "stale",
    "needinfo_remind_days": 0,  # Bugzilla needinfo: propose a reminder when the reporter has not answered after this many days (0: never)
    "needinfo_remind_message": "We are still waiting for the information requested above ({days} days so far). Without it this bug may be closed as incomplete.",
    "needinfo_close_days": 0,  # propose closing (INCOMPLETE) this many days after the reminder was published (0: never)
    "needinfo_close_message": "Closing as incomplete: the requested information was not provided within {days} days of the reminder. Please reopen with the details if this still happens.",
    "stale_close_days": 0,  # 0: never; else propose closing an issue idle this long (after it was nudged)
    "stale_close_message": "Closing this issue after {days} days without activity. Feel free to reopen it if it is still relevant.",
    "spam_action": "off",  # off | label | close: what to propose for issues that look like spam
    "spam_label": "spam",
    "priority_rules": [],  # "label:keyword|keyword" rules; the first whose keyword appears in a new issue adds its label
    "retention_days": None,  # None: server default (--retention-days); 0: keep forever
}

_BOOLS = ("review_prs", "review_on_update", "triage_issues", "skip_draft_prs", "triage_labels", "labels_from_history",
          "comment_on_non_duplicates", "dry_run", "pr_memory", "assign_reviewers", "check_linked_issues", "require_linked_issue", "ci_context", "patch_hygiene", "require_signoff", "incremental_review", "inline_comments", "chunk_large_diffs", "lens_synthesis", "review_commands", "ask_missing_info", "needinfo_flag", "repo_context", "suggested_changes", "link_prs_to_issues", "track_replies")
_ENUMS = {
    "review_mode": ("context", "tools", "hybrid"),
    "duplicate_action": ("comment", "comment_label", "comment_close"),
    "min_severity": SEVERITIES,
    "spam_action": ("off", "label", "close"),
    "digest": ("off", "daily", "weekly"),
}


def _str_list(value: Any, field: str) -> list[str]:
    if isinstance(value, str):
        value = [v for v in (x.strip() for x in value.split(",")) if v]
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        raise ValueError(f"policy.{field} must be a list of strings")
    return [v.strip() for v in value if v.strip()]


# The policy keys a model preset sets: how reviews are run and priced, not what they do.
PRESET_POLICY_KEYS = ("second_model", "lenses", "lens_models", "synthesis_model", "lens_synthesis", "lens_preflight",
                      "llm_price_in", "llm_price_out", "llm_prices")
PRESET_PROVIDERS = ("heuristic", "openai", "anthropic", "ollama")


def normalize_preset(raw: Any) -> dict[str, Any]:
    """A model preset (name, description, llm provider/model/base URL, model-related policy keys); raises ValueError.
    It never holds an API key: each project supplies its own."""
    if not isinstance(raw, dict):
        raise ValueError("preset must be an object")
    name, description = str(raw.get("name", "")).strip(), str(raw.get("description", "")).strip()
    if not 1 <= len(name) <= 60:
        raise ValueError("name must be 1-60 characters")
    if len(description) > 200:
        raise ValueError("description must be at most 200 characters")
    llm_in, pol_in = raw.get("llm") or {}, raw.get("policy") or {}
    if not isinstance(llm_in, dict) or not isinstance(pol_in, dict):
        raise ValueError("llm and policy must be objects")
    if set(llm_in) - {"provider", "model", "base_url"}:
        raise ValueError("llm may only hold provider, model and base_url (a preset never stores an API key)")
    llm = {k: str(llm_in.get(k, "")).strip()[:200] for k in ("provider", "model", "base_url")}
    llm["provider"] = llm["provider"] or "heuristic"
    if llm["provider"] not in PRESET_PROVIDERS:
        raise ValueError("llm.provider must be " + "|".join(PRESET_PROVIDERS))
    if set(pol_in) - set(PRESET_POLICY_KEYS):
        raise ValueError("policy may only hold: " + ", ".join(PRESET_POLICY_KEYS))
    norm = normalize_policy(pol_in)  # validates the values and how they fit together
    return {"name": name, "description": description, "llm": llm, "policy": {k: norm[k] for k in PRESET_POLICY_KEYS if k in pol_in}}


def normalize_policy(raw: dict[str, Any] | None) -> dict[str, Any]:
    """Merge `raw` over the defaults and validate every field; raises ValueError."""
    raw = raw or {}
    if not isinstance(raw, dict):
        raise ValueError("policy must be an object")
    out = copy.deepcopy(DEFAULT_POLICY)
    for key, value in raw.items():
        if key not in DEFAULT_POLICY:
            raise ValueError(f"unknown policy field: {key}")
        out[key] = value
    for key in _BOOLS:
        if not isinstance(out[key], bool):
            raise ValueError(f"policy.{key} must be a boolean")
    for key, allowed in _ENUMS.items():
        if out[key] not in allowed:
            raise ValueError(f"policy.{key} must be one of {', '.join(allowed)}")
    for key, lo, hi in (("window_days", 1, 3650), ("suggest_reviewers", 0, 10), ("max_diff_bytes", 1_000, 10_000_000), ("stale_days", 0, 3650), ("stale_close_days", 0, 3650), ("needinfo_remind_days", 0, 3650), ("needinfo_close_days", 0, 3650), ("sync_hours", 0, 8760), ("poll_minutes", 0, 1440), ("poll_batch", 1, 100), ("sla_hours", 0, 8760), ("repo_context_bytes", 1000, 200000), ("approvals_required", 1, 5), ("close_approvals_required", 1, 5)):
        if isinstance(out[key], bool) or not isinstance(out[key], int) or not lo <= out[key] <= hi:
            raise ValueError(f"policy.{key} must be an integer between {lo} and {hi}")
    rd = out["retention_days"]
    if rd is not None and (isinstance(rd, bool) or not isinstance(rd, int) or not 0 <= rd <= 36500):
        raise ValueError("policy.retention_days must be null or an integer between 0 and 36500")
    for key in ("daily_llm_calls", "daily_llm_tokens"):
        v = out[key]
        if v is not None and (isinstance(v, bool) or not isinstance(v, int) or not 0 <= v <= 10**10):
            raise ValueError(f"policy.{key} must be null or a non-negative integer")
    for key in ("llm_price_in", "llm_price_out", "daily_llm_cost"):
        v = out[key]
        if v is None and key == "daily_llm_cost":
            continue
        if isinstance(v, bool) or not isinstance(v, (int, float)) or not 0 <= v <= 10**6:
            raise ValueError(f"policy.{key} must be a non-negative number" + (" or null" if key == "daily_llm_cost" else ""))
        out[key] = float(v)
    out["llm_prices"] = [e.strip() for e in out["llm_prices"]]
    if len(out["llm_prices"]) > 50 or not all(len(e) <= 200 and re.fullmatch(r"\S+: *\d+(\.\d+)? +\d+(\.\d+)?", e) for e in out["llm_prices"]):
        raise ValueError("policy.llm_prices must be at most 50 entries of the form `model: price_in price_out`")
    out["llm_prices"] = [f"{e.rpartition(':')[0]}: {' '.join(e.rpartition(':')[2].split())}" for e in out["llm_prices"]]
    sd = out["suppress_after_dismissals"]
    if isinstance(sd, bool) or not isinstance(sd, int) or not 0 <= sd <= 1000:
        raise ValueError("policy.suppress_after_dismissals must be an integer between 0 and 1000")
    mf = out["auto_publish_max_findings"]
    if mf is not None and (isinstance(mf, bool) or not isinstance(mf, int) or not 0 <= mf <= 1000):
        raise ValueError("policy.auto_publish_max_findings must be null or an integer between 0 and 1000")
    for key in ("duplicate_threshold", "auto_publish_min_confidence", "auto_close_min_confidence"):
        v = out[key]
        if isinstance(v, bool) or not isinstance(v, (int, float)) or not 0 <= v <= 1:
            raise ValueError(f"policy.{key} must be a number between 0 and 1")
        out[key] = float(v)
    for key in ("ignore_authors", "ignore_labels", "skip_paths", "manual_paths", "ignore_patterns", "cross_project_duplicates", "mail_reply_cc", "priority_rules", "pr_label_rules", "triage_statuses", "triage_assignees", "allowed_verdicts", "auto_publish_verdicts", "label_vocabulary", "lenses", "lens_preflight", "lens_models", "llm_prices"):
        out[key] = _str_list(out[key], key)
    out["triage_statuses"] = [s.upper() for s in out["triage_statuses"]]
    out["lenses"] = list(dict.fromkeys(out["lenses"]))
    if len(out["lenses"]) > 12 or not all(re.fullmatch(r"[a-z0-9-]{1,64}", n) for n in out["lenses"]):
        raise ValueError("policy.lenses must be at most 12 names of lowercase letters, digits and dashes")
    if len(out["lens_preflight"]) > 20 or not all(len(e) <= 500 and re.fullmatch(r"[a-z0-9-]{1,64}: *\S.*", e) for e in out["lens_preflight"]):
        raise ValueError("policy.lens_preflight must be at most 20 entries of the form `skill: script [args]`")
    if len(out["lens_models"]) > 12 or not all(len(e) <= 200 and re.fullmatch(r"[a-z0-9-]{1,64}: *\S+", e) for e in out["lens_models"]):
        raise ValueError("policy.lens_models must be entries of the form `lens: model`")
    out["lens_models"] = [f"{e.split(':', 1)[0]}: {e.split(':', 1)[1].strip()}" for e in out["lens_models"]]
    if any(e.split(":")[0] not in out["lenses"] for e in out["lens_models"]):
        raise ValueError("policy.lens_models may only name lenses listed in policy.lenses")
    if not isinstance(out["synthesis_model"], str) or len(out["synthesis_model"]) > 100:
        raise ValueError("policy.synthesis_model must be a model name of at most 100 characters (empty for none)")
    out["synthesis_model"] = out["synthesis_model"].strip()
    if any(e.split(":")[0] not in out["lenses"] for e in out["lens_preflight"]):
        raise ValueError("policy.lens_preflight may only name skills listed in policy.lenses")
    for key in ("allowed_verdicts", "auto_publish_verdicts"):
        bad = [v for v in out[key] if v not in VERDICTS]
        if bad:
            raise ValueError(f"policy.{key} contains unknown verdicts: {', '.join(bad)}")
    out["label_vocabulary"] = list(dict.fromkeys(x.strip() for x in out["label_vocabulary"] if x.strip()))
    if not isinstance(out["needs_info_label"], str):
        raise ValueError("policy.needs_info_label must be a string (empty for none)")
    out["needs_info_label"] = out["needs_info_label"].strip()
    out["ignore_patterns"] = [p.lower() for p in out["ignore_patterns"]]
    if not isinstance(out["review_guidelines"], str) or len(out["review_guidelines"]) > 4000:
        raise ValueError("policy.review_guidelines must be text of at most 4000 characters")
    out["review_guidelines"] = out["review_guidelines"].strip()
    if not isinstance(out["path_rules"], str) or len(out["path_rules"]) > 4000:
        raise ValueError("policy.path_rules must be text of at most 4000 characters")
    out["path_rules"] = out["path_rules"].strip()
    if not isinstance(out["second_model"], str) or len(out["second_model"]) > 100:
        raise ValueError("policy.second_model must be a model name of at most 100 characters (empty for none)")
    out["second_model"] = out["second_model"].strip()
    for line in out["path_rules"].splitlines():
        if line.strip() and not (":" in line and line.split(":", 1)[0].strip() and line.split(":", 1)[1].strip()):
            raise ValueError(f"policy.path_rules line needs the form `glob: guideline`: {line.strip()[:60]}")
    out["ignore_authors"] = [a.lower() for a in out["ignore_authors"]]
    out["ignore_labels"] = [a.lower() for a in out["ignore_labels"]]
    pub = out["publish"]
    if not isinstance(pub, dict):
        raise ValueError("policy.publish must be an object")
    merged = dict(DEFAULT_POLICY["publish"])
    merged.update(pub)
    if set(merged) != {"pr_review", "issue_triage"} or any(m not in ("manual", "auto") for m in merged.values()):
        raise ValueError("policy.publish must set pr_review and issue_triage to 'manual' or 'auto'")
    out["publish"] = merged
    if not isinstance(out["duplicate_label"], str) or not out["duplicate_label"].strip():
        raise ValueError("policy.duplicate_label must be a non-empty string")
    out["duplicate_label"] = out["duplicate_label"].strip()
    if not isinstance(out["stale_message"], str) or not out["stale_message"].strip():
        raise ValueError("policy.stale_message must be a non-empty string")
    if not isinstance(out["stale_label"], str):
        raise ValueError("policy.stale_label must be a string (empty for none)")
    out["stale_label"] = out["stale_label"].strip()
    for key in ("stale_close_message", "spam_label", "needinfo_remind_message", "needinfo_close_message"):
        if not isinstance(out[key], str) or not out[key].strip():
            raise ValueError(f"policy.{key} must be a non-empty string")
    for key, shape in (("priority_rules", "label:keyword|keyword"), ("pr_label_rules", "label:glob|glob")):
        for rule in out[key]:
            label, _, words = rule.partition(":")
            if not label.strip() or not [w for w in words.split("|") if w.strip()]:
                raise ValueError(f"policy.{key} entry {rule!r} must look like {shape}")
    return out


def filter_findings(policy: dict[str, Any], findings: list[Any]) -> list[Any]:
    """Drop findings the project asked not to see: ignored pattern keys and anything below `min_severity`."""
    floor = SEVERITIES.index(policy["min_severity"])
    ignored = set(policy["ignore_patterns"])
    return [f for f in findings if f.pattern_key not in ignored
            and (str(f.severity).lower() not in SEVERITIES or SEVERITIES.index(str(f.severity).lower()) >= floor)]


def dismissed_patterns(rows: list[dict[str, Any]], threshold: int) -> dict[str, int]:
    """Pattern keys dismissed in at least `threshold` of the given review items (their `detail` dicts) -> count."""
    counts: dict[str, int] = {}
    for detail in rows:
        gone = set(detail.get("dismissed") or [])
        for key in {f["pattern_key"] for f in detail.get("findings") or [] if f.get("finding_id") in gone and f.get("pattern_key")}:
            counts[key] = counts.get(key, 0) + 1
    return {k: n for k, n in counts.items() if threshold > 0 and n >= threshold}


def path_guidelines(rules: str, paths: list[str]) -> str:
    """The `glob: guideline` lines of `rules` whose glob matches a changed file, as prompt text."""
    out = []
    for line in rules.splitlines():
        glob, _, text = line.partition(":")
        if text.strip() and any(fnmatch.fnmatchcase(p, glob.strip()) for p in paths):
            out.append(f"- For changes under {glob.strip()}: {text.strip()}")
    return "\n".join(out)


def pr_labels(rules: list[str], paths: list[str]) -> list[str]:
    """Labels of the `label:glob|glob` rules that match at least one changed file, in rule order."""
    out: list[str] = []
    for rule in rules:
        label, _, globs = rule.partition(":")
        if label.strip() not in out and any(matches_any(p, [g.strip() for g in globs.split("|") if g.strip()]) for p in paths):
            out.append(label.strip())
    return out


def matches_any(path: str, globs: list[str]) -> bool:
    # shortcut: fnmatch semantics, so `*` also crosses `/` (`docs/*` covers docs/a/b.md); no `**` special-casing
    return any(fnmatch.fnmatchcase(path, g) for g in globs)


def effective_verdict(policy: dict[str, Any], verdict: str) -> str:
    """Downgrade verdicts the bot is not allowed to post to a plain comment."""
    return verdict if verdict in policy["allowed_verdicts"] else "comment"


def should_auto_publish(policy: dict[str, Any], kind: str, *, verdict: str = "", confidence: float | None = None,
                        is_duplicate: bool = False, findings: int = 0, paths: list[str] | None = None) -> bool:
    if kind == "pr_review":
        if any(matches_any(f, policy["manual_paths"]) for f in paths or []):
            return False
        cap = policy["auto_publish_max_findings"]
        return (policy["publish"]["pr_review"] == "auto" and verdict in policy["auto_publish_verdicts"]
                and (cap is None or findings <= cap))
    if kind == "issue_triage":
        if policy["publish"]["issue_triage"] != "auto":
            return False
        if not is_duplicate:
            return True  # plain triage comments carry no destructive action
        need = policy["auto_close_min_confidence"] if policy["duplicate_action"] == "comment_close" else policy["auto_publish_min_confidence"]
        return (confidence or 0.0) >= need
    return False
