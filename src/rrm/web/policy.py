"""Per-project policy: defaults, validation, and publish-mode decisions."""

from __future__ import annotations

import copy
import fnmatch
import re
from dataclasses import dataclass
from typing import Any, Callable

VERDICTS = ("approve", "comment", "request_changes")
SEVERITIES = ("info", "low", "medium", "high", "critical")  # ascending

@dataclass(frozen=True)
class Field:
    """A policy key: its default, and a check that returns the cleaned value or raises ValueError saying what it must be."""

    default: Any
    check: Callable[[Any], Any]


def flag(default: bool) -> Field:
    def check(v: Any) -> bool:
        if not isinstance(v, bool):
            raise ValueError("must be a boolean")
        return v
    return Field(default, check)


def choice(default: str, *allowed: str) -> Field:
    def check(v: Any) -> str:
        if v not in allowed:
            raise ValueError(f"must be one of {', '.join(allowed)}")
        return v
    return Field(default, check)


def whole(default: int | None, lo: int, hi: int, null: bool = False) -> Field:
    def check(v: Any) -> int | None:
        if v is None and null:
            return None
        if isinstance(v, bool) or not isinstance(v, int) or not lo <= v <= hi:
            raise ValueError(f"must be {'null or ' if null else ''}an integer between {lo} and {hi}")
        return v
    return Field(default, check)


def number(default: float | None, lo: float, hi: float, null: bool = False) -> Field:
    def check(v: Any) -> float | None:
        if v is None and null:
            return None
        if isinstance(v, bool) or not isinstance(v, (int, float)) or not lo <= v <= hi:
            raise ValueError(f"must be {'null or ' if null else ''}a number between {lo} and {hi}")
        return float(v)
    return Field(default, check)


def text(default: str, most: int = 0, needed: bool = False) -> Field:
    def check(v: Any) -> str:
        if not isinstance(v, str) or (needed and not v.strip()):
            raise ValueError("must be a non-empty string" if needed else "must be a string (empty for none)")
        if most and len(v) > most:
            raise ValueError(f"must be text of at most {most} characters")
        return v.strip()
    return Field(default, check)


def strings(*default: str, shape: str = "", pattern: str = "", most: int = 0, unique: bool = False,
            fold: Callable[[str], str] = str) -> Field:
    """A list of strings, also accepted as one comma-separated string. Each entry must match `pattern`, described by `shape`."""
    def check(v: Any) -> list[str]:
        if isinstance(v, str):
            v = v.split(",")
        if not isinstance(v, list) or not all(isinstance(x, str) for x in v):
            raise ValueError("must be a list of strings")
        out = [fold(x.strip()) for x in v if x.strip()]
        if unique:
            out = list(dict.fromkeys(out))
        if most and len(out) > most:
            raise ValueError(f"must have at most {most} entries")
        for x in out:
            if pattern and not re.fullmatch(pattern, x):
                raise ValueError(f"entry {x[:60]!r} must look like {shape}")
        return out
    return Field(list(default), check)


def verdicts(*default: str) -> Field:
    names = strings(*default)

    def check(v: Any) -> list[str]:
        out = names.check(v)
        if bad := [x for x in out if x not in VERDICTS]:
            raise ValueError(f"contains unknown verdicts: {', '.join(bad)}")
        return out
    return Field(names.default, check)


def _one_space(entry: str) -> str:
    """`name:  a   b` -> `name: a b`; the name itself may contain colons."""
    name, colon, rest = entry.rpartition(":")
    return f"{name}: {' '.join(rest.split())}" if colon else entry


def _path_rules(v: Any) -> str:
    v = text("", most=4000).check(v)
    for line in v.splitlines():
        glob, _, guideline = line.partition(":")
        if line.strip() and not (glob.strip() and guideline.strip()):
            raise ValueError(f"line needs the form `glob: guideline`: {line.strip()[:60]}")
    return v


def _publish(v: Any) -> dict[str, str]:
    if not isinstance(v, dict):
        raise ValueError("must be an object")
    merged = {**FIELDS["publish"].default, **v}
    if set(merged) != {"pr_review", "issue_triage"} or any(m not in ("manual", "auto") for m in merged.values()):
        raise ValueError("must set pr_review and issue_triage to 'manual' or 'auto'")
    return merged


# Everything the server knows about a key is its line here; the browser has its label and help (static/, POLICY_SECTIONS).
FIELDS: dict[str, Field] = {
    "review_prs": flag(True),
    "review_on_update": flag(True),
    "triage_issues": flag(True),
    "review_mode": choice("hybrid", "context", "tools", "hybrid"),
    "window_days": whole(30, 1, 3650),
    "max_diff_bytes": whole(200_000, 1000, 10_000_000),
    "skip_draft_prs": flag(True),
    "ignore_authors": strings(fold=str.lower),
    "ignore_labels": strings(fold=str.lower),
    "suggest_reviewers": whole(0, 0, 10),  # 0: off; else name up to this many past contributors on matching topics in the review
    "path_rules": Field("", _path_rules),  # one rule per line, `glob: guideline`: extra reviewer instructions for PRs touching matching files
    "review_guidelines": text("", most=4000),  # free text added to the reviewer's prompt: house style, things to focus on
    "ignore_patterns": strings(fold=str.lower),  # finding pattern keys (e.g. "missing-tests") that are never reported for this project
    "min_severity": choice("info", *SEVERITIES),  # findings below this severity are dropped
    "chunk_large_diffs": flag(True),  # review diffs larger than one prompt file by file instead of truncating them
    "review_commands": flag(True),  # a maintainer comment `/rrm review` on a PR queues a fresh review
    "mail_reply_cc": strings(),  # extra recipients of review replies to patches received by e-mail (the mailing list)
    "assign_reviewers": flag(False),  # when a review is published, also request the suggested reviewers (needs suggest_reviewers)
    "cross_project_duplicates": strings(),  # slugs of other projects whose issues also count as duplicate candidates
    "suppress_after_dismissals": whole(0, 0, 1000),  # 0 = off; a pattern admins dismissed in this many reviews is left out of new ones
    "check_linked_issues": flag(False),  # flag linked issues that are already closed or look unrelated to the PR
    "require_linked_issue": flag(False),  # with check_linked_issues: also flag a PR that links no issue
    "ci_context": flag(False),  # tell the model which CI checks fail and mention failing/pending checks in the review
    "patch_hygiene": flag(False),  # note long/empty/fixup commit subjects, trailing whitespace and conflict markers
    "require_signoff": flag(False),  # with patch_hygiene: every commit needs a Signed-off-by trailer
    "incremental_review": flag(False),  # after a push, review only files whose diff changed and carry over earlier findings
    "inline_comments": flag(True),  # attach findings to the changed lines when the forge supports it
    "pr_memory": flag(True),  # note linked issues ("fixes #N") and similar earlier PRs in the review
    "skip_paths": strings(),  # globs: a PR whose changed files ALL match is not reviewed (docs-only, generated code...)
    "manual_paths": strings(),  # globs: a PR touching ANY matching file is never auto-published
    "publish": Field({"pr_review": "manual", "issue_triage": "manual"}, _publish),
    # Conservative: the bot may comment or request changes, but never approve on its own.
    "allowed_verdicts": verdicts("comment", "request_changes"),
    "auto_publish_verdicts": verdicts("approve", "comment"),
    "duplicate_threshold": number(0.6, 0, 1),
    "auto_publish_min_confidence": number(0.9, 0, 1),
    "auto_close_min_confidence": number(0.97, 0, 1),  # closing a duplicate automatically needs more certainty than commenting
    "daily_llm_calls": whole(None, 0, 10**10, null=True),  # None: unlimited; else LLM calls per UTC day, then jobs wait for midnight
    "daily_llm_tokens": whole(None, 0, 10**10, null=True),
    "sla_hours": whole(0, 0, 8760),
    "digest": choice("off", "off", "daily", "weekly"),  # off | daily | weekly: a summary of queue, decisions, SLA and cost sent to the digest channels
    "approvals_required": whole(1, 1, 5),  # distinct approvers needed before a pending result is published
    "close_approvals_required": whole(1, 1, 5),  # the same for results that close an issue (four-eyes); above 1 they are never auto-published
    "assign_to": strings(),  # usernames; a new pending result goes to the one with the fewest pending items
    "escalate_to": strings(),  # usernames; a result still pending after escalate_after_hours is handed to one of them
    "escalate_after_hours": whole(0, 0, 8760),
    "track_replies": flag(False),  # the PR author's "fixed" / "won't fix" comment updates the memory of the last review
    "link_prs_to_issues": flag(False),  # a triaged issue gets a note naming reviewed PRs that say they fix it or resemble it
    "pr_label_rules": strings(shape="label:glob|glob", pattern=r"[^:]*[^:\s][^:]*:.*[^|\s].*"),  # "label:glob|glob": a PR touching a matching file gets the label when its review is published
    "second_model": text("", most=100),  # model name (same provider and key) that reviews again; only findings both agree on are kept
    "lenses": strings(shape="a name of lowercase letters, digits and dashes", pattern=r"[a-z0-9-]{1,64}", most=12, unique=True),  # built-in lenses (correctness, security, tests, api-compat, performance, maintainability) or installed skills; each reviews the PR from its angle
    "lens_preflight": strings(shape="skill: script [args]", pattern=r"(?=.{1,500}$)[a-z0-9-]{1,64}: *\S.*", most=20),  # "skill: script [args]": a script of that skill runs before the lens's first model round and its output is given to the model as fact
    "lens_models": strings(shape="lens: model", pattern=r"(?=.{1,200}$)[a-z0-9-]{1,64}: *\S+", most=12, fold=lambda e: re.sub(r": *", ": ", e, count=1)),  # "lens: model": that lens runs on this model (same provider and key) instead of the project's
    "synthesis_model": text("", most=100),  # model for the dedup and synthesis passes; empty: the project's
    "lens_synthesis": flag(True),  # with lenses: also merge duplicate findings and write the summary with the model (two more calls)
    "suggested_changes": flag(False),  # ask for one-click ```suggestion fixes on line comments (GitHub, GitLab; Forgejo shows them as code)
    "repo_context": flag(False),  # also show the model the changed files as they are at the PR head (and likely test files)
    "repo_context_bytes": whole(24_000, 1000, 200_000),
    "llm_price_in": number(0.0, 0, 10**6),
    "llm_price_out": number(0.0, 0, 10**6),
    "llm_prices": strings(shape="model: price_in price_out", pattern=r"(?=.{1,200}$)\S+: *\d+(\.\d+)? +\d+(\.\d+)?", most=50, fold=_one_space),  # "model: price_in price_out" per million tokens, for models that cost differently from the two prices above
    "daily_llm_cost": number(None, 0, 10**6, null=True),
    "auto_publish_max_findings": whole(None, 0, 1000, null=True),  # None: no limit; else PR reviews with more findings wait for a human
    "duplicate_action": choice("comment", "comment", "comment_label", "comment_close"),
    "duplicate_label": text("duplicate", needed=True),
    "triage_labels": flag(False),
    "label_vocabulary": strings(unique=True),  # non-empty: model-suggested labels must come from this list
    "ask_missing_info": flag(False),  # ask reporters for what a bug report lacks
    "needs_info_label": text("needs-info"),
    "needinfo_flag": flag(False),  # Bugzilla: also set the needinfo flag on the reporter when information is missing
    "labels_from_history": flag(False),
    "comment_on_non_duplicates": flag(False),
    "dry_run": flag(False),
    "poll_minutes": whole(0, 0, 1440),  # 0: rely on webhooks; else also list open PRs/issues this often (for servers the forge cannot reach)
    "sync_hours": whole(0, 0, 8760),  # 0: only manual sync; else re-sync the issue memory this often (checked on the hourly tick)
    "triage_statuses": strings(fold=str.upper),  # Bugzilla: polling triages only bugs in these statuses (e.g. NEW, UNCONFIRMED); empty: every open bug
    "triage_assignees": strings(),  # Bugzilla: only bugs assigned to one of these logins (the default owner means "unassigned"); empty: anyone
    "poll_batch": whole(10, 1, 100),  # most issues one poll queues for triage; the rest wait for the next poll (bounds model cost)
    "stale_days": whole(0, 0, 3650),  # 0: never nudge; else propose a reminder on open issues idle this long
    "stale_message": text("This issue has had no activity for {days} days. Is it still relevant? If so, please add an update; otherwise it may be closed.", needed=True),
    "stale_label": text("stale"),
    "needinfo_remind_days": whole(0, 0, 3650),  # Bugzilla needinfo: propose a reminder when the reporter has not answered after this many days (0: never)
    "needinfo_remind_message": text("We are still waiting for the information requested above ({days} days so far). Without it this bug may be closed as incomplete.", needed=True),
    "needinfo_close_days": whole(0, 0, 3650),  # propose closing (INCOMPLETE) this many days after the reminder was published (0: never)
    "needinfo_close_message": text("Closing as incomplete: the requested information was not provided within {days} days of the reminder. Please reopen with the details if this still happens.", needed=True),
    "stale_close_days": whole(0, 0, 3650),  # 0: never; else propose closing an issue idle this long (after it was nudged)
    "stale_close_message": text("Closing this issue after {days} days without activity. Feel free to reopen it if it is still relevant.", needed=True),
    "spam_action": choice("off", "off", "label", "close"),  # off | label | close: what to propose for issues that look like spam
    "spam_label": text("spam", needed=True),
    "priority_rules": strings(shape="label:keyword|keyword", pattern=r"[^:]*[^:\s][^:]*:.*[^|\s].*"),  # "label:keyword|keyword" rules; the first whose keyword appears in a new issue adds its label
    "retention_days": whole(None, 0, 36_500, null=True),  # None: server default (--retention-days); 0: keep forever
}
DEFAULT_POLICY: dict[str, Any] = {key: field.default for key, field in FIELDS.items()}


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
    if unknown := next((key for key in raw if key not in FIELDS), None):
        raise ValueError(f"unknown policy field: {unknown}")
    out = copy.deepcopy(DEFAULT_POLICY)
    for key, value in raw.items():
        try:
            out[key] = FIELDS[key].check(value)
        except ValueError as exc:
            raise ValueError(f"policy.{key} {exc}") from None
    for key, names in (("lens_models", "lenses"), ("lens_preflight", "skills")):
        if any(e.split(":")[0] not in out["lenses"] for e in out[key]):
            raise ValueError(f"policy.{key} may only name {names} listed in policy.lenses")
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
