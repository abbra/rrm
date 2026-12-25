"""What a project's settings may be: names, forge addresses, credentials and the model address. No database access."""

from __future__ import annotations

import re
import secrets
from typing import Any
from urllib.parse import urlsplit

from .. import urlguard
from .policy import normalize_policy

SLUG = re.compile(r"[a-z0-9][a-z0-9-]{0,39}")
FORGES = ("github", "gitlab", "forgejo", "bitbucket", "bugzilla", "gerrit", "azure")
PROVIDERS = ("heuristic", "openai", "anthropic", "ollama")


def same_forge(slot: dict[str, Any], forge: str, host: str) -> bool:
    """A stored token belongs to one forge and base URL, including any installation path."""
    return slot["forge"] == forge and slot["host"].rstrip("/") == host.rstrip("/")


def host_guarded(project: dict[str, Any] | None, host: str, restricted: bool) -> bool:
    """Whether requests to a forge host must stay on public addresses: a host the project uses keeps its rule, a new one gets
    it from who enters it (`restricted`: a project admin)."""
    known = []
    if project:
        known.append((project["host"], bool(project["host_guarded"])))
        if tracker := project["tracker"]:
            known.append((tracker["host"], bool(tracker.get("guarded"))))
    rules = [guarded for h, guarded in known if h.rstrip("/") == host.rstrip("/")]
    return all(rules) if rules else restricted and bool(host)


def validate_bugzilla_host(host: str) -> None:
    try:
        urlguard.check(host, resolve=False)
        parts = urlsplit(host)
        if not host.startswith(("http://", "https://")) or parts.username is not None or re.search(r"[\s?#]", host):
            raise ValueError
    except ValueError:
        raise ValueError("enter the Bugzilla server URL without credentials or a query (https://bugzilla.example.org)") from None


def _location(forge: Any, repo: Any, host: Any, where: str = "") -> dict[str, str]:
    """Where a repository or product lives; `where` is the prefix of the field names in messages."""
    forge, repo, host = str(forge).lower(), str(repo or "").strip(), str(host).strip()
    forge = "forgejo" if forge == "gitea" else forge  # same API and webhooks
    if forge not in FORGES:
        raise ValueError(f"{where}forge must be one of {', '.join(FORGES)}")
    if forge == "bugzilla":
        validate_bugzilla_host(host)
        if not repo:
            raise ValueError(f"{'a Bugzilla tracker' if where else 'Bugzilla'} needs a product name")
    else:
        repo = repo.strip("/")
        if "/" not in repo:
            raise ValueError(f"{where}repo must look like owner/name (or group/project)")
    return {"forge": forge, "repo": repo, "host": host}


def _github_app(given: dict[str, Any], stored: dict[str, Any], forge: str) -> dict[str, str]:
    app = {"app_id": str(given.get("app_id", stored.get("app_id", ""))).strip(),
           "installation_id": str(given.get("installation_id", stored.get("installation_id", ""))).strip(),
           "private_key": str(given.get("private_key") or stored.get("private_key", "")).strip()}
    if forge != "github":
        raise ValueError("GitHub App credentials only work with the github forge")
    if not (app["app_id"].isdigit() and app["installation_id"].isdigit()):
        raise ValueError("github_app.app_id and installation_id must be numbers")
    if not app["private_key"].startswith("-----BEGIN"):
        raise ValueError("github_app.private_key must be the app's PEM private key")
    return app


def _model_guarded(llm: dict[str, Any], old: dict[str, Any] | None, presets: list[dict[str, Any]], restricted: bool) -> bool:
    """Whether requests to the model must stay on public addresses. A preset's address is trusted, an unchanged one keeps its
    rule, and a project admin may only enter a public one."""
    def address(x: dict[str, Any]) -> tuple[str, str]:
        return x["provider"], x["base_url"].rstrip("/")

    if any(address(p["llm"]) == address(llm) for p in presets):
        return False
    if old and address(llm) == address(old):
        return bool(old.get("guarded"))
    if not restricted or not llm["base_url"]:
        return False
    if old and old["base_url"] and not old.get("guarded") and old["provider"] == llm["provider"]:
        raise ValueError("the model address was set by a global admin and cannot be edited; choose a model preset or another provider")
    if llm["provider"] != "heuristic":
        try:
            urlguard.check(llm["base_url"], private=False)
        except ValueError as exc:
            raise ValueError(f"model address: {exc}. Choose a model preset, or ask a global admin to set it") from None
    return True  # checked again at every request: DNS answers change


def checked(data: dict[str, Any], existing: dict[str, Any] | None, presets: list[dict[str, Any]], *, restricted: bool) -> dict[str, Any]:
    """The settings to store for `data` over `existing`, secrets in clear text; raises ValueError.

    Empty tokens keep the stored values only on the same forge and server. `restricted`: entered by a project admin, who may
    only add public forge addresses, and point the model at a public address or at one from a preset."""
    old = existing or {"slug": "", "forge": "", "repo": "", "host": "", "bot_login": "", "enabled": True, "tracker": None, "policy": None}
    slug = str(data.get("slug", old["slug"])).strip().lower()
    if existing and slug != existing["slug"]:
        raise ValueError("slug cannot be changed")
    if not SLUG.fullmatch(slug):
        raise ValueError("slug must be 1-40 chars of a-z, 0-9, '-'")
    home = _location(*(data.get(k, old[k]) for k in ("forge", "repo", "host")))

    # The forges this project already has a token for. Tokens are kept as entered (`env:NAME`), not as resolved.
    old_tracker = {k: v for k, v in old["tracker"].items() if k != "ref"} | {"token": old["tracker"]["ref"]} if old["tracker"] else None
    old_home = {**existing, "token": existing["refs"]["token"]} if existing else None

    def token(given: Any, at: dict[str, Any], *slots: dict[str, Any] | None) -> str:
        """The new token, or the one stored for this forge: moving a forge between the two slots keeps its token."""
        return str(given or "") or next((s["token"] for s in slots if s and same_forge(s, at["forge"], at["host"])), "")

    tracker = old_tracker
    if "tracker" in data:
        t = data["tracker"] or {}
        tracker = None  # null or empty: issues are on the project's own forge again
        if t.get("forge"):
            at = _location(t["forge"], t.get("repo"), t.get("host", ""), "tracker.")
            tracker = {**at, "token": token(t.get("token"), at, old_tracker, old_home), "guarded": host_guarded(existing, at["host"], restricted)}

    given = data.get("llm") or {}
    llm: dict[str, Any] = {**existing["llm"], "api_key": existing["refs"]["api_key"]} if existing else {"provider": "heuristic", "model": "", "base_url": "", "api_key": ""}
    llm |= {k: str(given[k]).strip() for k in ("provider", "model", "base_url") if k in given}
    if given.get("api_key"):
        llm["api_key"] = str(given["api_key"])
    if "github_app" in data:  # {} removes it; an empty private_key keeps the stored one
        app = llm.pop("github_app", None)
        if data["github_app"]:
            llm["github_app"] = _github_app(data["github_app"], app or {}, home["forge"])
    if llm["provider"] not in PROVIDERS:
        raise ValueError(f"llm.provider must be {'|'.join(PROVIDERS)}")
    llm["guarded"] = _model_guarded(llm, existing and existing["llm"], presets, restricted)

    policy = normalize_policy(data.get("policy", old["policy"]))
    secret = str(data.get("webhook_secret") or "") or (existing["refs"]["webhook_secret"] if existing else secrets.token_hex(16))
    if len(secret) < 8:
        raise ValueError("webhook_secret must be at least 8 characters")
    return {
        **home, "slug": slug, "name": str(data.get("name") or slug).strip(), "enabled": bool(data.get("enabled", old["enabled"])),
        "bot_login": str(data.get("bot_login", old["bot_login"])).strip(), "tracker": tracker, "llm": llm,
        "policy": policy,
        "token": token(data.get("token"), home, old_home, old_tracker), "webhook_secret": secret,
        "host_guarded": host_guarded(existing, home["host"], restricted),
    }
