"""Command-line interface for Request Review Memory (`rrm`)."""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
from dataclasses import asdict
from pathlib import Path
from typing import Any

from .config import ForgeEndpoint, RRMConfig
from .context import ContextBuilder
from .forges import create_forge_adapter
from .ingestors import (
    ingest_forum_source,
    ingest_git_repo,
    ingest_hyperkitty_json,
    ingest_maildir,
    ingest_mbox,
    parse_diff_submission,
    parse_format_patch,
    parse_git_range_submission,
    parse_github_pr,
)
from .llm import create_llm_client
from .mcp_server import serve_stdio
from .models import ContributorNote, Submission
from .reviewer import ReviewEngine
from .storage import StoreBundle, inspect_database, merge_database
from .tools import MemoryToolRegistry
from .topics import TopicClassifier
from .trends import TrendAnalyzer


def _resolve_forge_adapter(args: argparse.Namespace, cfg: RRMConfig, *, role: str):
    ep = cfg.get_forge(role)
    forge_name = getattr(args, "forge", None) or (ep.forge if ep else "")
    if not forge_name:
        raise ValueError(
            f"No forge specified and no '{role}' forge configured. "
            f"Pass --forge or run `rrm config set-forge --role {role} --forge ...`."
        )
    repo = getattr(args, "forge_repo", "") or (ep.repo if ep else "")
    host = getattr(args, "forge_host", "") or (ep.host if ep else "")
    remote = getattr(args, "forge_remote", "") or (ep.remote if ep else "")
    # An explicit --forge flag must not override a configured --no-cli preference.
    no_cli = bool(getattr(args, "no_cli", False)) or (ep is not None and not ep.use_cli)
    cwd_arg = getattr(args, "repo", "")
    cwd = cwd_arg if cwd_arg and cwd_arg != "." else None
    token = getattr(args, "forge_token", "") or getattr(args, "github_token", "") or ""
    if forge_name.strip().lower() == "bugzilla" and not token:
        token = os.environ.get("BUGZILLA_API_KEY", "")
    return create_forge_adapter(
        forge_name,
        repo=repo,
        host=host,
        remote=remote,
        cwd=cwd,
        token=token,
        use_cli=not no_cli,
    )


def _load_submission_from_args(args: argparse.Namespace, classifier: TopicClassifier, cfg: RRMConfig) -> Submission:
    if getattr(args, "diff", None):
        diff_text = sys.stdin.read() if args.diff == "-" else Path(args.diff).read_text(encoding="utf-8", errors="replace")
        return parse_diff_submission(
            diff_text,
            classifier,
            title=args.title or "",
            author_name=args.author_name or "unknown",
            author_email=args.author_email or "",
            description=args.description or "",
        )
    if getattr(args, "patch", None):
        return parse_format_patch(args.patch, classifier)
    if getattr(args, "git_range", None):
        return parse_git_range_submission(args.repo, args.git_range, classifier, title=args.title or "")
    if getattr(args, "github_pr", None):
        return parse_github_pr(args.github_pr, classifier, token=args.github_token or "")
    if getattr(args, "forge", None) or getattr(args, "pr_id", None):
        if not getattr(args, "pr_id", None):
            raise ValueError("--pr-id is required when fetching from a forge")
        adapter = _resolve_forge_adapter(args, cfg, role="prs")
        return adapter.fetch_submission(str(args.pr_id), classifier)
    raise ValueError("Provide one of --diff, --patch, --git-range, --github-pr, or --pr-id (with --forge or configured prs forge)")


def _print_json(data: Any) -> None:
    print(json.dumps(data, indent=2))


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="rrm",
        description="Request Review Memory: stateful AI code review with per-source SQLite memory.",
    )
    parser.add_argument("--data-dir", default=".rrm", help="Directory containing per-source SQLite DBs (default: .rrm)")
    sub = parser.add_subparsers(dest="command", required=True)

    # init
    p_init = sub.add_parser("init", help="Initialize a deployment data directory and SQLite databases")
    p_init.add_argument("--project-id", default="default", help="Project identifier")
    p_init.add_argument("--origin-id", default="", help="Unique origin identifier for this deployment")

    # status
    sub.add_parser("status", help="Show database paths and record counts")

    # config (split-forge & project settings)
    p_cfg = sub.add_parser("config", help="View or configure project & split-forge bindings")
    cfg_sub = p_cfg.add_subparsers(dest="cfg_cmd", required=True)
    cfg_sub.add_parser("show", help="Show current configuration")
    p_cfg_f = cfg_sub.add_parser("set-forge", help="Bind a forge to a role (issues, prs, or default)")
    p_cfg_f.add_argument("--role", choices=["issues", "prs", "default"], required=True)
    p_cfg_f.add_argument("--forge", choices=["github", "gh", "gitlab", "glab", "forgejo", "fj", "gitea"], required=True)
    p_cfg_f.add_argument("--forge-repo", default="", help="Repo slug (owner/repo or group/project)")
    p_cfg_f.add_argument("--forge-host", default="", help="Host (e.g. codeberg.org, gitlab.example.com)")
    p_cfg_f.add_argument("--forge-remote", default="", help="Git remote name (for fj)")
    p_cfg_f.add_argument("--no-cli", action="store_true", help="Prefer REST API over CLI for this role")

    # ingest
    p_ingest = sub.add_parser("ingest", help="Ingest history from Git, mailing lists, or forums/issues")
    ing_sub = p_ingest.add_subparsers(dest="ingest_kind", required=True)

    p_ig = ing_sub.add_parser("git", help="Ingest commits from a Git repository")
    p_ig.add_argument("repo", nargs="?", default=".", help="Path to Git repo (default: .)")
    p_ig.add_argument("--rev-range", default="HEAD", help="Git revision range (default: HEAD)")
    p_ig.add_argument("--since", default="", help="Limit commits since date (e.g. '90 days ago')")
    p_ig.add_argument("--max-count", type=int, default=500, help="Max commits to ingest")
    p_ig.add_argument("--branch", default="", help="Optional branch label")

    p_iml = ing_sub.add_parser("ml", help="Ingest mailing list archive (mbox, maildir, hyperkitty JSON)")
    p_iml.add_argument("format", choices=["mbox", "maildir", "hyperkitty"], help="Archive format")
    p_iml.add_argument("path", help="Path to mbox file, Maildir directory, or HyperKitty JSON file")
    p_iml.add_argument("--list-name", default="", help="Mailing list name")

    p_if = ing_sub.add_parser("forum", help="Ingest forum or issue tracker items from JSON/URL")
    p_if.add_argument(
        "source",
        choices=["discourse", "github", "gitlab", "forgejo", "pagure", "bugzilla"],
        help="Source platform",
    )
    p_if.add_argument("path_or_url", help="Local JSON file path or REST API URL")

    p_iforge = ing_sub.add_parser("forge", help="Ingest issues directly via gh, glab, or fj CLI (uses configured 'issues' forge if omitted)")
    p_iforge.add_argument("forge", nargs="?", default="", choices=["", "github", "gh", "gitlab", "glab", "forgejo", "fj", "gitea"])
    p_iforge.add_argument("--forge-repo", default="", help="Repository slug (owner/repo or group/project)")
    p_iforge.add_argument("--forge-host", default="", help="Custom forge host (e.g. gitlab.example.com, codeberg.org)")
    p_iforge.add_argument("--forge-remote", default="", help="Git remote name (for fj)")
    p_iforge.add_argument("--repo", default="", help="Local git repo working directory")
    p_iforge.add_argument("--state", choices=["open", "closed", "all"], default="all")
    p_iforge.add_argument("--limit", type=int, default=50)
    p_iforge.add_argument("--forge-token", default="", help="API token (if using REST fallback)")
    p_iforge.add_argument("--no-cli", action="store_true", help="Force REST API instead of gh/glab/fj CLI")

    # trends
    p_tr = sub.add_parser("trends", help="Compute or inspect general & per-topic project trends")
    tr_sub = p_tr.add_subparsers(dest="trends_cmd", required=True)

    p_tr_upd = tr_sub.add_parser("update", help="Recompute and save trends across all source DBs")
    p_tr_upd.add_argument("--window-days", type=int, default=30, help="Lookback window in days")

    p_tr_show = tr_sub.add_parser("show", help="Show project or topic trend")
    p_tr_show.add_argument("--topic", default="", help="Specific topic (omit for project-wide trend)")
    p_tr_show.add_argument("--window-days", type=int, default=30, help="Lookback window in days")
    p_tr_show.add_argument("--json", action="store_true", help="Output JSON")

    # contributors
    p_co = sub.add_parser("contributors", help="Inspect or manage per-contributor review notes")
    co_sub = p_co.add_subparsers(dest="contrib_cmd", required=True)
    co_sub.add_parser("list", help="List tracked contributors")

    p_co_show = co_sub.add_parser("show", help="Show a contributor's profile and recurring notes")
    p_co_show.add_argument("identifier", help="Email, handle, or display name")
    p_co_show.add_argument("--all", action="store_true", help="Include resolved notes")
    p_co_show.add_argument("--json", action="store_true", help="Output JSON")

    p_co_note = co_sub.add_parser("add-note", help="Manually add a contributor review note")
    p_co_note.add_argument("--email", default="", help="Contributor email")
    p_co_note.add_argument("--name", default="", help="Contributor display name")
    p_co_note.add_argument("--pattern", required=True, help="Normalized pattern_key (e.g. missing-tests)")
    p_co_note.add_argument("--category", default="maintainability", help="Finding category")
    p_co_note.add_argument("--severity", default="medium", choices=["info", "low", "medium", "high", "critical"])
    p_co_note.add_argument("--summary", required=True, help="Actionable note for future reviews")

    p_co_res = co_sub.add_parser("resolve-note", help="Mark a contributor note as resolved")
    p_co_res.add_argument("identifier", help="Contributor ID or email")
    p_co_res.add_argument("pattern", help="pattern_key to resolve")

    p_co_alias = co_sub.add_parser("add-alias", help="Link a cross-forge handle/email alias to a contributor")
    p_co_alias.add_argument("identifier", help="Canonical contributor ID or email")
    p_co_alias.add_argument("alias_type", help="Alias kind (e.g. github, forgejo, gitlab, email)")
    p_co_alias.add_argument("alias_value", help="Alias value (e.g. GitHub username)")

    # Shared submission flags helper
    def add_submission_args(p: argparse.ArgumentParser) -> None:
        g = p.add_mutually_exclusive_group(required=False)
        g.add_argument("--diff", help="Path to unified diff file (or '-' for stdin)")
        g.add_argument("--patch", help="Path to git format-patch file")
        g.add_argument("--git-range", help="Git revision range (e.g. main..HEAD)")
        g.add_argument("--github-pr", help="Path to GitHub PR JSON or GitHub API URL")
        p.add_argument("--forge", choices=["github", "gh", "gitlab", "glab", "forgejo", "fj", "gitea"], default="", help="Fetch PR/MR via gh, glab, or fj CLI (defaults to configured 'prs' forge when --pr-id is set)")
        p.add_argument("--pr-id", default="", help="PR/MR number/ID (uses --forge or configured 'prs' forge)")
        p.add_argument("--forge-repo", default="", help="Forge repo slug (owner/repo or group/project)")
        p.add_argument("--forge-host", default="", help="Custom forge host")
        p.add_argument("--forge-remote", default="", help="Git remote name (for fj)")
        p.add_argument("--forge-token", default="", help="Forge API token (REST fallback)")
        p.add_argument("--no-cli", action="store_true", help="Force REST API instead of gh/glab/fj CLI")
        p.add_argument("--repo", default=".", help="Git repo path for --git-range or forge CLI cwd (default: .)")
        p.add_argument("--title", default="", help="Override submission title")
        p.add_argument("--author-name", default="", help="Author name (for --diff)")
        p.add_argument("--author-email", default="", help="Author email (for --diff)")
        p.add_argument("--description", default="", help="Submission description (for --diff)")
        p.add_argument("--github-token", default="", help="Optional GitHub API token")

    # context
    p_ctx = sub.add_parser("context", help="Generate a long-term context pack for any LLM")
    add_submission_args(p_ctx)
    p_ctx.add_argument("--window-days", type=int, default=30, help="Trend window in days")
    p_ctx.add_argument("--format", choices=["markdown", "json"], default="markdown", help="Output format")
    p_ctx.add_argument("--concise", action="store_true", help="Compact summary mode")
    p_ctx.add_argument("--max-chars", type=int, default=16000, help="Character budget for markdown output")

    # review
    p_rev = sub.add_parser("review", help="Run a stateful pull-request / patch review")
    add_submission_args(p_rev)
    p_rev.add_argument("--provider", choices=["heuristic", "openai", "anthropic", "ollama"], default="heuristic")
    p_rev.add_argument("--model", default="", help="Model name for chosen provider")
    p_rev.add_argument("--api-key", default="", help="API key (falls back to provider env var)")
    p_rev.add_argument("--base-url", default="", help="Custom API base URL")
    p_rev.add_argument("--mode", choices=["context", "tools", "hybrid"], default="hybrid")
    p_rev.add_argument("--window-days", type=int, default=30)
    p_rev.add_argument("--no-persist", action="store_true", help="Do not save review or update contributor notes")
    p_rev.add_argument("--post-comment", action="store_true", help="Post review summary back to PR/MR via --forge")
    p_rev.add_argument("--json", action="store_true", help="Output review as JSON")

    # tools
    p_tools = sub.add_parser("tools", help="List or invoke advertised LLM memory tools")
    t_sub = p_tools.add_subparsers(dest="tools_cmd", required=True)
    p_tl = t_sub.add_parser("list", help="List tool schemas")
    p_tl.add_argument("--schema", choices=["generic", "openai", "anthropic", "mcp"], default="generic")
    p_tc = t_sub.add_parser("call", help="Execute a memory tool")
    p_tc.add_argument("name", help="Tool name")
    p_tc.add_argument("--args", default="{}", help="JSON object of tool arguments")

    # db
    p_db = sub.add_parser("db", help="Inspect or merge per-source SQLite databases across deployments")
    db_sub = p_db.add_subparsers(dest="db_cmd", required=True)
    p_db_in = db_sub.add_parser("inspect", help="Inspect metadata and counts of a SQLite DB file")
    p_db_in.add_argument("db_path", help="Path to SQLite .db file")
    p_db_mg = db_sub.add_parser("merge", help="Merge another deployment's SQLite DB into this deployment")
    p_db_mg.add_argument("source_db", help="Path to external SQLite .db file")

    # mcp-serve
    sub.add_parser("mcp-serve", help="Start stdio JSON-RPC 2.0 MCP server advertising memory tools")

    # web
    p_web = sub.add_parser("web", help="Web admin UI + webhook backend for tracking projects")
    web_sub = p_web.add_subparsers(dest="web_cmd", required=True)
    p_ws = web_sub.add_parser("serve", help="Serve the admin UI, webhook endpoints and background worker "
                                            "(state lives in --data-dir: web.db and projects/<slug>/)")
    p_ws.add_argument("--host", default="127.0.0.1", help="Bind address (default 127.0.0.1; put TLS in front for anything else)")
    p_ws.add_argument("--port", type=int, default=8080)
    p_ws.add_argument("--public-url", default="", help="External base URL shown in webhook instructions")
    p_ws.add_argument("--workers", type=int, default=1, help="Background worker threads")
    p_ws.add_argument("--secure-cookies", action="store_true", help="Mark the session cookie Secure (set when behind HTTPS)")
    p_ws.add_argument("--metrics-token", default="", help="Enable GET /metrics (Prometheus) for this bearer token; also $RRM_METRICS_TOKEN")
    p_ws.add_argument("--retention-days", type=int, default=90, help="Delete finished jobs, published/dropped outbox items, "
                      "events and webhook deliveries older than this (0 = keep forever; default 90)")
    p_ws.add_argument("--audit-retention-days", type=int, default=365, help="Delete audit log entries older than this (0 = keep forever; default 365)")
    p_ws.add_argument("--tls-cert", default="", help="Serve HTTPS with this certificate chain (needs --tls-key); implies Secure cookies")
    p_ws.add_argument("--tls-key", default="", help="Private key for --tls-cert")
    p_ws.add_argument("--trusted-proxy", action="append", default=[], metavar="CIDR",
                      help="Trust X-Forwarded-For from this proxy network (repeatable), so logs and login throttling see real client IPs")
    p_ws.add_argument("--oidc-issuer", default="", help="Enable OpenID Connect sign-in with this issuer URL "
                      "(needs --public-url, --oidc-client-id and $RRM_OIDC_CLIENT_SECRET; redirect URI is <public-url>/api/oidc/callback)")
    p_ws.add_argument("--oidc-client-id", default="")
    p_ws.add_argument("--oidc-default-role", choices=("member", "viewer", "approver", "admin"), default="member",
                      help="Role of users without a mapped group; member sees only projects they are added to")
    p_ws.add_argument("--oidc-role-claim", default="", help="ID-token claim that lists the user's groups (e.g. groups); the role is then re-evaluated at every sign-in")
    p_ws.add_argument("--oidc-role-map", default="", help="group=role pairs, comma-separated (e.g. rrm-admins=admin,devs=approver); highest match wins")
    p_ws.add_argument("--scim-token", default="", help="Enable SCIM 2.0 user provisioning at /scim/v2 for this bearer token; also $RRM_SCIM_TOKEN")
    p_ws.add_argument("--block-private-urls", action="store_true", help="Refuse outbound requests (forges, webhooks, OIDC) to loopback and private addresses, except model addresses set by a global admin; link-local is always refused")
    p_ws.add_argument("--scim-default-role", choices=("member", "viewer", "approver", "admin"), default="member")
    p_ws.add_argument("--ldap-url", default="", help="Enable LDAP sign-in (ldaps://host or ldap://host with --ldap-starttls)")
    p_ws.add_argument("--ldap-user-dn", default="", help="User DN template, e.g. uid={user},ou=people,dc=example,dc=org")
    p_ws.add_argument("--ldap-starttls", action="store_true")
    p_ws.add_argument("--ldap-ca-file", default="")
    p_ws.add_argument("--ldap-default-role", choices=("member", "viewer", "approver", "admin"), default="member")
    p_ws.add_argument("--ldap-role-map", default="", help="group-DN=role pairs separated by ';' (the user's memberOf values); highest match wins")
    p_ws.add_argument("--oidc-allowed-domain", default="", help="Only accept e-mail addresses at this domain")
    p_ws.add_argument("--log-format", choices=("text", "json"), default="text", help="json: one JSON object per log line")
    p_ws.add_argument("--backup-dir", default="", help="Write timestamped backups here (outside --data-dir; created 0700, archives hold secret.key)")
    p_ws.add_argument("--backup-hours", type=float, default=24.0, help="Minimum hours between scheduled backups (default 24; checked hourly)")
    p_ws.add_argument("--backup-keep", type=int, default=7, help="Scheduled backups to keep (default 7)")
    p_ws.add_argument("--backup-command", default="", help="Run after each scheduled backup to copy it off-site; {file} is the archive (e.g. 'rclone copy {file} remote:rrm'); no shell")
    p_ws.add_argument("--skills-dir", action="append", default=[], help="Directory of review skills (taba layout: <name>/SKILL.md, <name>/scripts/); repeatable. Their scripts run on this host with the server's rights")
    p_ws.add_argument("--skills-cwd", default="", help="Working directory of skill scripts (default: a temporary directory per review)")
    p_ws.add_argument("--skill-timeout", type=int, default=30, help="Seconds a skill tool call may run (default 30)")
    p_ws.add_argument("--preflight-timeout", type=int, default=600, help="Seconds a lens preflight script may run (default 600)")
    p_ws.add_argument("--lens-concurrency", type=int, default=3, help="Review lenses of one pull request that run at the same time (default 3)")
    p_ws.add_argument("--admin-user", default="", help="Create this admin on first start with the password from $RRM_ADMIN_PASSWORD")
    for name, helptext in (("queue", "List queue items of a running server"), ("show", "Show one queue item"),
                           ("approve", "Approve (and publish) a queue item"), ("drop", "Drop a queue item")):
        p_wc = web_sub.add_parser(name, help=f"{helptext} (API token in $RRM_TOKEN, server in $RRM_URL)")
        p_wc.add_argument("--url", default="", help="Server URL (default $RRM_URL or http://127.0.0.1:8080)")
        p_wc.add_argument("--token", default="", help="API token (default $RRM_TOKEN)")
        if name == "queue":
            p_wc.add_argument("--status", default="pending", help="pending|approved|published|dropped|failed (default pending)")
        else:
            p_wc.add_argument("id", type=int)
    p_wp = web_sub.add_parser("provision", help="Create projects for the repositories of a forge organisation and print the forge-side setup "
                              "(dry run unless --apply; API token in $RRM_TOKEN, server in $RRM_URL)")
    p_wp.add_argument("--url", default="", help="Server URL (default $RRM_URL or http://127.0.0.1:8080)")
    p_wp.add_argument("--token", default="", help="API token (default $RRM_TOKEN)")
    p_wp.add_argument("--forge", required=True, choices=["github", "gitlab", "forgejo", "bitbucket"])
    p_wp.add_argument("--org", required=True, help="GitHub/Forgejo organisation (or GitHub user), GitLab group (subgroups included), Bitbucket workspace")
    p_wp.add_argument("--host", default="", help="Forge server for self-hosted instances (default: the public one)")
    p_wp.add_argument("--source-token-env", default="", help="Environment variable holding a token that may list the organisation (default: the forge's usual $GITHUB_TOKEN, $GITLAB_TOKEN, ...)")
    p_wp.add_argument("--include", action="append", default=[], help="Only repositories whose name matches this glob (repeatable; e.g. 'lib-*')")
    p_wp.add_argument("--exclude", action="append", default=[], help="Skip repositories whose name matches this glob (repeatable)")
    p_wp.add_argument("--topic", action="append", default=[], help="Only repositories with this topic (repeatable; GitHub and GitLab)")
    p_wp.add_argument("--visibility", choices=["all", "public", "private"], default="all")
    p_wp.add_argument("--archived", action="store_true", help="Include archived repositories (skipped by default)")
    p_wp.add_argument("--forks", action="store_true", help="Include forks (skipped by default)")
    p_wp.add_argument("--limit", type=int, default=0, help="At most this many repositories (0 = all)")
    p_wp.add_argument("--slug-prefix", default="", help="Prepend to every project slug")
    p_wp.add_argument("--preset", default="", help="Model preset (by name, from the server) whose LLM choice and policy every project starts with")
    p_wp.add_argument("--policy-json", default="", help="JSON file of policy keys applied over the preset")
    p_wp.add_argument("--llm-key-env", default="", help="Environment variable with the LLM API key to store on every project")
    p_wp.add_argument("--project-token-env", default="", help="Environment variable with the forge token to store on every project (never printed)")
    p_wp.add_argument("--bot-login", default="", help="Username of the bot account, so rrm ignores its own comments")
    p_wp.add_argument("--disabled", action="store_true", help="Create the projects disabled; enable them when the forge side is ready")
    p_wp.add_argument("--register-webhooks", action="store_true", help="Also create the forge webhook of every new project (needs --project-token-env and the server's --public-url)")
    p_wp.add_argument("--apply", action="store_true", help="Create the projects (default: only show the plan)")
    p_wb = web_sub.add_parser("backup", help="Write a consistent .tar.gz of the data dir (includes secret.key; keep it private)")
    p_wb.add_argument("out", help="Archive to create (must not exist)")
    p_wv = web_sub.add_parser("verify-backup", help="Check a backup archive (members, web.db, SQLite integrity) without restoring it")
    p_wv.add_argument("archive")
    p_we = web_sub.add_parser("eval", help="Score the duplicate detector against labelled issues (see rrm.web.evaluate)")
    p_we.add_argument("dataset", help="JSON file with issues and labels")
    p_we.add_argument("--threshold", type=float, default=0.6, help="duplicate_threshold to report (default 0.6, the policy default)")
    p_wer = web_sub.add_parser("eval-review", help="Score the PR reviewer against labelled diffs (see rrm.web.evalreview)")
    p_wer.add_argument("dataset", help="JSON file with cases")
    p_wer.add_argument("--provider", default="heuristic", help="openai|anthropic|ollama|heuristic (default heuristic; others read --api-key)")
    p_wer.add_argument("--model", default="")
    p_wer.add_argument("--api-key", default="")
    p_wer.add_argument("--base-url", default="")
    p_wer.add_argument("--guidelines", default="", help="Review guidelines to try, as a policy's review_guidelines")
    web_sub.add_parser("rotate-key", help="Re-encrypt stored secrets under a new key (server must be stopped)")
    p_wr = web_sub.add_parser("restore", help="Unpack a backup into --data-dir (server must be stopped)")
    p_wr.add_argument("archive")
    p_wr.add_argument("--force", action="store_true", help="Overwrite an existing web.db")

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    try:
        return _run(args)
    except (ValueError, json.JSONDecodeError, OSError, sqlite3.Error) as exc:
        print(f"rrm: {exc}", file=sys.stderr)
        return 1


def _run(args: argparse.Namespace) -> int:  # noqa: C901  one branch per command
    if args.command == "init":
        cfg = RRMConfig(data_dir=args.data_dir, project_id=args.project_id, origin_id=args.origin_id)
        cfg.save()
        with StoreBundle(cfg) as bundle:
            _print_json(bundle.summary_stats())
        return 0

    if args.command == "web" and args.web_cmd in ("queue", "show", "approve", "drop"):
        from .web import client  # noqa: PLC0415

        print(client.run(args))
        return 0

    if args.command == "web" and args.web_cmd == "provision":
        from .web import provision  # noqa: PLC0415

        try:
            print(provision.run(args))
        except ValueError as exc:
            print(f"rrm: {exc}", file=sys.stderr)
            return 1
        return 0

    if args.command == "web" and args.web_cmd == "eval":
        from .web import evaluate  # noqa: PLC0415

        print(evaluate.run(args.dataset, args.threshold))
        return 0

    if args.command == "web" and args.web_cmd == "eval-review":
        from .web import evalreview  # noqa: PLC0415

        print(evalreview.run(args.dataset, args.provider, args.model, args.api_key, args.base_url, args.guidelines))
        return 0

    if args.command == "web" and args.web_cmd == "rotate-key":
        import os  # noqa: PLC0415

        from .web import rotate  # noqa: PLC0415

        n, key = rotate.rotate(args.data_dir)
        if os.environ.get("RRM_SECRET_KEY"):
            print(f"re-encrypted {n} secrets; set RRM_SECRET_KEY to the new key before starting the server:\n{key}")
        else:
            print(f"re-encrypted {n} secrets; new key in {args.data_dir}/secret.key, old one kept as secret.key.prev (delete it once verified)")
        return 0

    if args.command == "web" and args.web_cmd in ("backup", "restore", "verify-backup"):
        from .web import backup  # noqa: PLC0415

        if args.web_cmd == "backup":
            print(f"backed up {backup.backup(args.data_dir, args.out)} files to {args.out}")
        elif args.web_cmd == "verify-backup":
            print(f"ok: {backup.verify(args.archive)} files")
        else:
            print(f"restored {backup.restore(args.archive, args.data_dir, force=args.force)} files into {args.data_dir}")
        return 0

    if args.command == "web":
        from .web.serve import serve  # noqa: PLC0415  (keeps CLI start-up light)

        return serve(args.data_dir, host=args.host, port=args.port, public_url=args.public_url,
                     workers=args.workers, secure_cookies=args.secure_cookies, admin_user=args.admin_user,
                     metrics_token=args.metrics_token, retention_days=args.retention_days,
                     audit_retention_days=args.audit_retention_days,
                     tls_cert=args.tls_cert, tls_key=args.tls_key, trusted_proxies=tuple(args.trusted_proxy), log_format=args.log_format,
                     backup_dir=args.backup_dir, backup_hours=args.backup_hours, backup_keep=args.backup_keep, backup_command=args.backup_command,
                     skills_dirs=tuple(args.skills_dir), skills_cwd=args.skills_cwd, skill_timeout=args.skill_timeout, preflight_timeout=args.preflight_timeout, lens_concurrency=args.lens_concurrency,
                     oidc_issuer=args.oidc_issuer, oidc_client_id=args.oidc_client_id,
                     oidc_default_role=args.oidc_default_role, oidc_allowed_domain=args.oidc_allowed_domain,
                     oidc_role_claim=args.oidc_role_claim, oidc_role_map=args.oidc_role_map,
                     ldap_url=args.ldap_url, ldap_user_dn=args.ldap_user_dn, ldap_starttls=args.ldap_starttls,
                     ldap_default_role=args.ldap_default_role, ldap_role_map=args.ldap_role_map, ldap_ca_file=args.ldap_ca_file,
                     scim_token=args.scim_token, scim_default_role=args.scim_default_role,
                     block_private_urls=args.block_private_urls)

    if args.command == "db" and args.db_cmd == "inspect":
        _print_json(inspect_database(args.db_path))
        return 0

    cfg = RRMConfig.load(args.data_dir)
    if not cfg.config_path.exists():
        cfg.save()
    classifier = TopicClassifier(cfg.topic_rules)

    with StoreBundle(cfg) as bundle:
        if args.command == "status":
            _print_json(bundle.summary_stats())
            return 0

        if args.command == "config":
            if args.cfg_cmd == "show":
                _print_json(
                    {
                        "data_dir": str(cfg.data_dir),
                        "project_id": cfg.project_id,
                        "origin_id": cfg.origin_id,
                        "forges": {role: asdict(ep) for role, ep in cfg.forges.items()},
                        "shared_dbs": cfg.shared_dbs,
                    }
                )
                return 0
            if args.cfg_cmd == "set-forge":
                cfg.forges[args.role] = ForgeEndpoint(
                    forge=args.forge,
                    repo=args.forge_repo,
                    host=args.forge_host,
                    remote=args.forge_remote,
                    use_cli=not args.no_cli,
                )
                cfg.save()
                _print_json({"role": args.role, "endpoint": asdict(cfg.forges[args.role])})
                return 0

        if args.command == "ingest":
            if args.ingest_kind == "git":
                n = ingest_git_repo(
                    args.repo,
                    bundle.git,
                    classifier,
                    rev_range=args.rev_range,
                    since=args.since,
                    max_count=args.max_count,
                    branch=args.branch,
                )
                _print_json({"ingested": n, "db": str(bundle.git.path)})
                return 0
            if args.ingest_kind == "ml":
                if args.format == "mbox":
                    n = ingest_mbox(args.path, bundle.mailing_lists, classifier, list_name=args.list_name)
                elif args.format == "maildir":
                    n = ingest_maildir(args.path, bundle.mailing_lists, classifier, list_name=args.list_name)
                else:
                    n = ingest_hyperkitty_json(args.path, bundle.mailing_lists, classifier, list_name=args.list_name)
                _print_json({"ingested": n, "db": str(bundle.mailing_lists.path)})
                return 0
            if args.ingest_kind == "forum":
                n = ingest_forum_source(args.source, args.path_or_url, bundle.forums, classifier)
                _print_json({"ingested": n, "db": str(bundle.forums.path)})
                return 0
            if args.ingest_kind == "forge":
                adapter = _resolve_forge_adapter(args, cfg, role="issues")
                items = adapter.fetch_issues(classifier, state=args.state, limit=args.limit)
                n = bundle.forums.upsert_many(items)
                _print_json({"forge": adapter.forge_name, "ingested": n, "db": str(bundle.forums.path)})
                return 0

        if args.command == "trends":
            analyzer = TrendAnalyzer(bundle)
            if args.trends_cmd == "update":
                pt, tts = analyzer.compute_and_save(window_days=args.window_days)
                _print_json({"project_trend": asdict(pt), "topics_updated": len(tts)})
                return 0
            if args.trends_cmd == "show":
                if args.topic:
                    tt = bundle.trends.get_topic_trend(args.topic, args.window_days)
                    if not tt:
                        analyzer.compute_and_save(window_days=args.window_days)
                        tt = bundle.trends.get_topic_trend(args.topic, args.window_days)
                    if not tt:
                        print(f"No trend data for topic {args.topic!r}", file=sys.stderr)
                        return 1
                    if args.json:
                        _print_json(asdict(tt))
                    else:
                        print(tt.summary)
                        for h in tt.recent_highlights:
                            print(f"  - [{h['source']}] {h['title']} ({str(h.get('date', ''))[:10]})")
                else:
                    pt = bundle.trends.get_project_trend(args.window_days)
                    if not pt:
                        pt, _ = analyzer.compute_and_save(window_days=args.window_days)
                    if args.json:
                        _print_json(asdict(pt))
                    else:
                        print(pt.summary)
                        for t in pt.active_topics[:8]:
                            print(
                                f"  - {t['topic']}: {t['commits']} commits, "
                                f"{t['ml_messages']} ML, {t['forum_items']} forum, {t['reviews']} reviews"
                            )
                return 0

        if args.command == "contributors":
            if args.contrib_cmd == "list":
                profiles = bundle.contributors.list_contributors()
                _print_json(
                    [
                        {
                            "contributor_id": p.contributor_id,
                            "display_name": p.display_name,
                            "primary_email": p.primary_email,
                            "total_submissions": p.total_submissions,
                            "active_notes": len(p.notes),
                        }
                        for p in profiles
                    ]
                )
                return 0
            if args.contrib_cmd == "show":
                prof = bundle.contributors.get_profile(args.identifier, include_resolved=args.all)
                if not prof:
                    print(f"Contributor not found: {args.identifier}", file=sys.stderr)
                    return 1
                if args.json:
                    _print_json(asdict(prof))
                else:
                    print(f"{prof.display_name} <{prof.primary_email}> ({prof.contributor_id})")
                    print(f"Submissions: {prof.total_submissions} | Findings: {prof.total_findings}")
                    for n in prof.notes:
                        print(
                            f"  - [{n.severity.upper()}][{n.status}] {n.pattern_key} "
                            f"({n.occurrences}x, {n.category}): {n.summary}"
                        )
                return 0
            if args.contrib_cmd == "add-note":
                cid = bundle.contributors.ensure_contributor(email=args.email, name=args.name)
                bundle.contributors.upsert_note(
                    ContributorNote(
                        contributor_id=cid,
                        pattern_key=args.pattern.strip().lower(),
                        category=args.category,
                        summary=args.summary,
                        severity=args.severity,
                    )
                )
                _print_json({"contributor_id": cid, "pattern_key": args.pattern.strip().lower(), "status": "active"})
                return 0
            if args.contrib_cmd == "resolve-note":
                cid = bundle.contributors.resolve_contributor_id(args.identifier)
                ok = bundle.contributors.set_note_status(cid, args.pattern.strip().lower(), "resolved")
                _print_json({"contributor_id": cid, "pattern_key": args.pattern, "resolved": ok})
                return 0 if ok else 1
            if args.contrib_cmd == "add-alias":
                cid = bundle.contributors.resolve_contributor_id(args.identifier)
                bundle.contributors.ensure_contributor(contributor_id=cid)
                bundle.contributors.add_alias(cid, args.alias_type, args.alias_value)
                _print_json(
                    {
                        "contributor_id": cid,
                        "alias_type": args.alias_type,
                        "alias_value": args.alias_value,
                    }
                )
                return 0

        if args.command == "context":
            submission = _load_submission_from_args(args, classifier, cfg)
            builder = ContextBuilder(bundle)
            if args.format == "json":
                print(builder.build_json(submission, window_days=args.window_days, concise=args.concise))
            else:
                print(
                    builder.build_markdown(
                        submission,
                        window_days=args.window_days,
                        concise=args.concise,
                        max_chars=args.max_chars,
                    )
                )
            return 0

        if args.command == "review":
            submission = _load_submission_from_args(args, classifier, cfg)
            client = create_llm_client(
                args.provider,
                model=args.model,
                api_key=args.api_key,
                base_url=args.base_url,
            )
            engine = ReviewEngine(bundle, client)
            record = engine.review(
                submission,
                mode=args.mode,
                window_days=args.window_days,
                persist=not args.no_persist,
            )
            post_result = None
            if args.post_comment:
                if not args.pr_id:
                    raise ValueError("--post-comment requires --pr-id")
                adapter = _resolve_forge_adapter(args, cfg, role="prs")
                post_result = adapter.post_review(str(args.pr_id), record)
            if args.json:
                payload = asdict(record)
                if post_result is not None:
                    payload["posted"] = post_result
                _print_json(payload)
            else:
                print(f"Review {record.review_id} | Verdict: {record.verdict.upper()} | Model: {record.model} ({record.mode})")
                print(f"Summary: {record.summary}")
                for f in record.findings:
                    loc = f"{f.file_path}:{f.line}" if f.line else f.file_path
                    print(f"  - [{f.severity.upper()}] {f.pattern_key} ({loc}): {f.message}")
                    if f.suggestion:
                        print(f"    Suggestion: {f.suggestion}")
                if post_result is not None:
                    print(f"Posted review to {post_result['forge']} PR/MR #{post_result['pr_id']} via {post_result['via']}.")
            return 0

        if args.command == "tools":
            reg = MemoryToolRegistry(bundle)
            if args.tools_cmd == "list":
                if args.schema == "openai":
                    _print_json(reg.openai_schemas())
                elif args.schema == "anthropic":
                    _print_json(reg.anthropic_schemas())
                elif args.schema == "mcp":
                    _print_json(reg.mcp_schemas())
                else:
                    _print_json(reg.list_tools())
                return 0
            if args.tools_cmd == "call":
                tool_args = json.loads(args.args)
                _print_json(reg.execute(args.name, tool_args))
                return 0

        if args.command == "db" and args.db_cmd == "merge":
            _print_json(merge_database(bundle, args.source_db))
            return 0

        if args.command == "mcp-serve":
            serve_stdio(MemoryToolRegistry(bundle))
            return 0

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
