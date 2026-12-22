"""Pre-provision rrm projects from a forge organisation: list its repositories, filter them, create the missing projects
(dry run unless `--apply`) and print what an admin must set up on the forge for them to work."""
from __future__ import annotations

import fnmatch
import json
import os
import re
import urllib.error
import urllib.parse
from pathlib import Path
from typing import Any

from ..forges import (BitbucketForgeAdapter, ForgejoForgeAdapter, GitHubForgeAdapter, GitLabForgeAdapter, _http_json,
                      _http_paged)
from .client import call

ADAPTERS = {"github": GitHubForgeAdapter, "gitlab": GitLabForgeAdapter, "forgejo": ForgejoForgeAdapter, "bitbucket": BitbucketForgeAdapter}
LIST_MAX = 5000


def list_repos(forge: str, org: str, host: str = "", token: str = "") -> list[dict[str, Any]]:
    """Every repository of the organisation / group / workspace as `{full_name, archived, fork, private, topics}`
    (`topics` is None where the forge does not report them)."""
    if forge not in ADAPTERS:
        raise ValueError(f"forge must be one of {', '.join(ADAPTERS)}")
    ad = ADAPTERS[forge](host=host, token=token, use_cli=False)
    base, headers, q = ad._api_base(), ad._api_headers(), urllib.parse.quote  # noqa: SLF001
    out: list[dict[str, Any]] = []
    try:
        if forge == "github":
            def page(root: str) -> Any:
                return lambda n: f"{base}/{root}/{q(org, safe='')}/repos?per_page=100&page={n}"
            try:
                raw = _http_paged(page("orgs"), headers, LIST_MAX, 100)
            except urllib.error.HTTPError as err:
                if err.code != 404:
                    raise
                raw = _http_paged(page("users"), headers, LIST_MAX, 100)  # a personal account, not an organisation
            out = [{"full_name": r["full_name"], "archived": bool(r.get("archived") or r.get("disabled")), "fork": bool(r.get("fork")),
                    "private": bool(r.get("private")), "topics": r.get("topics") or []} for r in raw]
        elif forge == "gitlab":
            raw = _http_paged(lambda n: f"{base}/groups/{q(org, safe='')}/projects?include_subgroups=true&per_page=100&page={n}",
                              headers, LIST_MAX, 100)
            out = [{"full_name": r["path_with_namespace"], "archived": bool(r.get("archived")), "fork": bool(r.get("forked_from_project")),
                    "private": r.get("visibility") != "public", "topics": r.get("topics") or r.get("tag_list") or []} for r in raw]
        elif forge == "forgejo":
            raw = _http_paged(lambda n: f"{base}/orgs/{q(org, safe='')}/repos?limit=50&page={n}", headers, LIST_MAX, 50)
            out = [{"full_name": r["full_name"], "archived": bool(r.get("archived")), "fork": bool(r.get("fork")),
                    "private": bool(r.get("private")), "topics": r.get("topics")} for r in raw]
        else:  # bitbucket: follow `next` links
            url: str | None = f"{base}/repositories/{q(org, safe='')}?pagelen=100"
            while url and len(out) < LIST_MAX:
                body = _http_json(url, headers)
                out += [{"full_name": r["full_name"], "archived": False, "fork": bool(r.get("parent")),
                         "private": bool(r.get("is_private")), "topics": None} for r in body.get("values", [])]
                url = body.get("next")
    except urllib.error.HTTPError as err:
        hint = {401: "the token is missing or wrong", 403: "the token may not list this organisation", 404: f"no organisation {org!r} visible to the token"}
        raise ValueError(f"{forge}: HTTP {err.code}: {hint.get(err.code, err.reason)}") from None
    except urllib.error.URLError as err:
        raise ValueError(f"cannot reach the {forge} server: {err.reason}") from None
    return out


def select(repos: list[dict[str, Any]], *, include: list[str] = (), exclude: list[str] = (), archived: bool = False, forks: bool = False,
           visibility: str = "all", topics: list[str] = ()) -> list[dict[str, Any]]:
    """Filter repositories. Globs (fnmatch, case-insensitive) match the name after the organisation (`sub/name` for GitLab subgroups);
    a repository needs to match one `include` (none given: all) and no `exclude`, and to carry every wanted topic."""
    if topics and any(r["topics"] is None for r in repos):
        raise ValueError("this forge does not report repository topics; drop --topic")
    org_len = lambda r: len(r["full_name"].split("/", 1)[0]) + 1  # noqa: E731
    out = []
    for r in repos:
        name = r["full_name"][org_len(r):].lower()
        if (r["archived"] and not archived) or (r["fork"] and not forks):
            continue
        if (visibility == "public" and r["private"]) or (visibility == "private" and not r["private"]):
            continue
        if include and not any(fnmatch.fnmatch(name, g.lower()) for g in include):
            continue
        if any(fnmatch.fnmatch(name, g.lower()) for g in exclude):
            continue
        if any(t not in (r["topics"] or []) for t in topics):
            continue
        out.append(r)
    return out


def make_slug(full_name: str, taken: set[str], prefix: str = "") -> str:
    """A server-valid slug (a-z, 0-9, '-', at most 40) from the repository path below the organisation; made unique with a number."""
    path = full_name.split("/", 1)[-1] if "/" in full_name else full_name
    base = re.sub(r"-+", "-", re.sub(r"[^a-z0-9]", "-", (prefix + path).lower())).strip("-")[:40].strip("-") or "project"
    slug, n = base, 1
    while slug in taken:
        n += 1
        tail = f"-{n}"
        slug = base[:40 - len(tail)].rstrip("-") + tail
    taken.add(slug)
    return slug


TOKEN_NEEDS = {
    "github": ["a dedicated bot account (or a GitHub App), a member of the organisation with Write access to the provisioned repositories",
               "token: classic `repo` (add `admin:repo_hook` only if rrm registers the webhooks), or fine-grained with Pull requests: read/write, Issues: read/write, "
               "Contents: read, Commit statuses: read, Checks: read, Metadata: read (Webhooks: read/write only to register them)"],
    "gitlab": ["a dedicated bot user, or a group access token, with the Developer role on the provisioned projects (Maintainer to register webhooks)",
               "token scope: `api`"],
    "forgejo": ["a dedicated bot user with Write access to the provisioned repositories",
                "token scopes: write:repository, write:issue, read:organization (write:repository also covers the webhooks)",
                "if rrm runs on a private network, allow it in the Forgejo/Gitea setting `[webhook] ALLOWED_HOST_LIST` or deliveries are refused"],
    "bitbucket": ["a repository or workspace access token with scopes repository, pullrequest:write, issue:write and webhook"],
}
WEBHOOK = {
    "github": "content type `application/json`, events: Pull requests, Issues, Issue comments, secret = the project's webhook secret",
    "gitlab": "triggers: Merge request events, Issues events, Comments (note events); Secret token = the project's webhook secret; keep SSL verification on",
    "forgejo": "type Forgejo/Gitea, content type `application/json`, events: Pull request, Issues, Issue comment, secret = the project's webhook secret",
    "bitbucket": "triggers: pull request created/updated/merged/declined/commented, issue created/updated; secret = the project's webhook secret",
}


def checklist(forge: str, org: str, public_url: str, slugs: list[str], registered: bool) -> str:
    """What an admin sets up on the forge side. Nothing here is read from the forge: it is what rrm needs, not what exists."""
    lines = ["", f"Setup on the {forge} side (organisation {org})", "-" * 44, "1. Bot identity"]
    lines += [f"   - {t}" for t in TOKEN_NEEDS[forge][:1]]
    lines += ["   - set the bot's username as `bot_login` on the projects (so rrm ignores its own comments), and paste its token into each project",
              "     (project page → Token), or give `--project-token-env` next time", "2. Token"]
    lines += [f"   - {t}" for t in TOKEN_NEEDS[forge][1:]]
    lines += ["   - the token is stored sealed on the rrm server; use the narrowest one that works and rotate it like any credential"]
    if not public_url:
        lines += ["3. Server", "   - start rrm with --public-url https://<host> (HTTPS, reachable from the forge): webhook URLs cannot be built without it,",
                  "     and 'Register webhook on forge' refuses to run. Without a reachable server set the policy `poll_minutes` instead."]
    else:
        lines += ["3. Webhooks" + ("  (registered by this run where it succeeded; verify them under Jobs & events → Deliveries)" if registered else ""),
                  f"   - one per repository, URL {public_url}/hooks/<slug>; {WEBHOOK[forge]}",
                  "   - every project has its own secret (project page, admins only), so organisation-wide hooks do not fit; use 'Register webhook on forge'",
                  "     on the project page, or run again with --register-webhooks and a token that may administer hooks"]
    lines += ["4. Optional", "   - branch protection is not needed: rrm only comments and labels, it never merges or blocks a merge",
              "   - labels used by triage are created by the forge on first use; create them beforehand if only maintainers may add new labels",
              "   - nothing above was checked against the forge: permission names follow the forge's documentation and the calls rrm makes",
              "", "Provisioned slugs: " + (", ".join(slugs) if slugs else "(none)")]
    return "\n".join(lines)


def run(args: Any) -> str:
    url, token = args.url or os.environ.get("RRM_URL", "http://127.0.0.1:8080"), args.token or os.environ.get("RRM_TOKEN", "")
    src_token = os.environ.get(args.source_token_env, "") if args.source_token_env else ""
    repos = select(list_repos(args.forge, args.org, args.host, src_token), include=args.include, exclude=args.exclude, archived=args.archived,
                   forks=args.forks, visibility=args.visibility, topics=args.topic)
    repos = repos[:args.limit] if args.limit else repos
    existing = call(url, token, "GET", "/api/projects")["items"]
    have = {(p["forge"], p["repo"].lower(), p.get("host") or "") for p in existing}
    taken = {p["slug"] for p in existing}
    base: dict[str, Any] = {"policy": {}, "llm": {}}
    if args.preset:
        found = next((p for p in call(url, token, "GET", "/api/presets")["items"] if p["name"] == args.preset), None)
        if not found:
            raise ValueError(f"no preset named {args.preset!r} on the server")
        base = {"policy": dict(found["policy"]), "llm": dict(found["llm"])}
    if args.policy_json:
        base["policy"].update(json.loads(Path(args.policy_json).read_text()))
    if args.llm_key_env:
        if not os.environ.get(args.llm_key_env):
            raise ValueError(f"${args.llm_key_env} is empty")
        base["llm"]["api_key"] = os.environ[args.llm_key_env]
    project_token = os.environ.get(args.project_token_env, "") if args.project_token_env else ""
    if args.project_token_env and not project_token:
        raise ValueError(f"${args.project_token_env} is empty")
    if args.register_webhooks and not project_token:
        raise ValueError("--register-webhooks needs --project-token-env (a token that may administer hooks)")

    out, slugs, todo = [f"{len(repos)} repositories match in {args.org} ({'apply' if args.apply else 'dry run: nothing is created; add --apply'})"], [], []
    for r in repos:
        if (args.forge, r["full_name"].lower(), args.host) in have:
            out.append(f"  exists   {r['full_name']}")
            continue
        slug = make_slug(r["full_name"], taken, args.slug_prefix)
        todo.append((slug, r))
        out.append(f"  create   {r['full_name']}  ->  {slug}" + ("  (private)" if r["private"] else ""))
    created = failed = 0
    registered = False
    if args.apply:
        for slug, r in todo:
            body: dict[str, Any] = {"slug": slug, "name": r["full_name"].split("/", 1)[-1], "forge": args.forge, "repo": r["full_name"], "host": args.host,
                                    "llm": base["llm"], "policy": base["policy"], "enabled": not args.disabled}
            if project_token:
                body["token"] = project_token
            if args.bot_login:
                body["bot_login"] = args.bot_login
            try:
                p = call(url, token, "POST", "/api/projects", body)
            except ValueError as exc:
                failed += 1
                out.append(f"  FAILED   {slug}: {exc}")
                continue
            created += 1
            slugs.append(slug)
            if args.register_webhooks:
                try:
                    call(url, token, "POST", f"/api/projects/{p['id']}/webhook", {})
                    registered = True
                    out.append(f"  webhook  {slug}: registered")
                except ValueError as exc:
                    failed += 1
                    out.append(f"  WEBHOOK  {slug}: {exc}")
        out.append(f"created {created}, failed {failed}")
    else:
        slugs = [s for s, _ in todo]
    public = call(url, token, "GET", "/api/session").get("public_url", "")
    return "\n".join(out) + "\n" + checklist(args.forge, args.org, public, slugs, registered)
