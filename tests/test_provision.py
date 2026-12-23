"""`rrm web provision`: list an organisation on a (mock) forge, filter, create the missing projects over the API, print the forge-side setup."""
from __future__ import annotations

import json
import secrets

import pytest

from rrm.cli import build_parser
from rrm.web import provision
from test_forges_rest import MockForge
from test_web import Harness, web  # noqa: F401


def repo(name: str, **kw):
    return {"full_name": f"acme/{name}", "name": name, "archived": False, "fork": False, "private": False, "topics": [], **kw}


@pytest.fixture
def forge():
    f = MockForge()
    f.responses[("GET", "/api/v3/orgs/acme/repos")] = [
        repo("widgets", topics=["python"]), repo("lib-core", topics=["python", "lib"]), repo("lib-old", archived=True), repo("lib-fork", fork=True),
        repo("secret", private=True), repo("docs"), repo("Weird Name.v2")]
    yield f
    f.srv.shutdown()


def args(web, forge, *extra, apply=False):
    _, t = web.req("POST", "/api/me/tokens", {"name": "prov"})
    argv = ["web", "provision", "--url", web.base, "--token", t["token"], "--forge", "github", "--org", "acme", "--host", forge.url, *extra]
    return build_parser().parse_args([*argv, "--apply"] if apply else argv)


def projects(web):
    return {p["slug"]: p for p in web.req("GET", "/api/projects")[1]["items"]}


def test_filters_select_repositories_and_default_skips_archived_forks():
    repos = [repo("widgets", topics=["python"]), repo("lib-core", topics=["lib"]), repo("lib-old", archived=True), repo("lib-fork", fork=True),
             repo("secret", private=True), repo("docs")]
    names = lambda **kw: [r["full_name"].split("/")[1] for r in provision.select(repos, **kw)]  # noqa: E731
    assert names() == ["widgets", "lib-core", "secret", "docs"]
    assert names(include=["lib-*"]) == ["lib-core"] and names(include=["LIB-*"], archived=True, forks=True) == ["lib-core", "lib-old", "lib-fork"]
    assert names(exclude=["lib-*", "secret"]) == ["widgets", "docs"]
    assert names(visibility="private") == ["secret"] and names(visibility="public") == ["widgets", "lib-core", "docs"]
    assert names(topics=["python"]) == ["widgets"]
    with pytest.raises(ValueError, match="topics"):
        provision.select([repo("x", topics=None)], topics=["a"])
    assert [r["full_name"] for r in provision.select([{**repo("sub/x"), "full_name": "grp/sub/x"}], include=["sub/*"])] == ["grp/sub/x"]  # GitLab subgroup


def test_slugs_are_valid_unique_and_bounded():
    taken = {"widgets"}
    assert provision.make_slug("acme/widgets", taken) == "widgets-2" and provision.make_slug("acme/Weird Name.v2", taken) == "weird-name-v2"
    assert provision.make_slug("grp/sub/Deep_Repo", taken, "x-") == "x-sub-deep-repo"
    long = provision.make_slug("acme/" + "a" * 60, taken)
    assert len(long) == 40 and provision.make_slug("acme/" + "a" * 60, taken) == "a" * 38 + "-2"


def test_dry_run_creates_nothing_and_apply_creates_only_the_missing(web, forge, monkeypatch):
    out = provision.run(args(web, forge, "--include", "lib-*", "--include", "widgets"))
    assert "dry run" in out and "create   acme/widgets  ->  widgets" in out and "acme/lib-core" in out and "lib-old" not in out
    assert projects(web) == {}
    assert "Setup on the github side" in out and "Bot identity" in out and "--public-url" in out  # test server has no public URL

    out = provision.run(args(web, forge, "--include", "widgets", "--disabled", "--bot-login", "rrm-bot", "--slug-prefix", "gh-", apply=True))
    assert "created 1, failed 0" in out and "Provisioned slugs: gh-widgets" in out
    p = projects(web)["gh-widgets"]
    assert p["repo"] == "acme/widgets" and p["forge"] == "github" and p["host"] == forge.url and p["enabled"] is False and p["bot_login"] == "rrm-bot"

    out = provision.run(args(web, forge, "--include", "widgets", "--include", "docs", "--slug-prefix", "gh-", apply=True))  # widgets exists now
    assert "exists   acme/widgets" in out and "created 1, failed 0" in out and sorted(projects(web)) == ["gh-docs", "gh-widgets"]


def test_preset_policy_and_secrets_are_applied_without_being_printed(web, forge, monkeypatch, tmp_path):
    web.req("POST", "/api/presets", {"name": "Careful", "llm": {"provider": "ollama", "model": "llama3:8b"}, "policy": {"lenses": ["security"]}})
    forge_token, llm_key = secrets.token_hex(16), secrets.token_hex(16)
    monkeypatch.setenv("FORGE_TOKEN_FOR_PROJECTS", forge_token)
    monkeypatch.setenv("LLM_KEY", llm_key)
    (tmp_path / "pol.json").write_text(json.dumps({"lenses": ["security", "tests"], "review_prs": True}))
    extra = ["--include", "docs", "--preset", "Careful", "--policy-json", str(tmp_path / "pol.json"), "--project-token-env", "FORGE_TOKEN_FOR_PROJECTS", "--llm-key-env", "LLM_KEY"]
    out = provision.run(args(web, forge, *extra, apply=True))
    assert forge_token not in out and llm_key not in out
    p = projects(web)["docs"]
    assert p["llm"]["provider"] == "ollama" and p["llm"]["model"] == "llama3:8b" and p["policy"]["lenses"] == ["security", "tests"]  # the file wins over the preset
    assert p["has_token"] is True and p["llm"]["has_api_key"] is True
    forge.requests.clear()
    with pytest.raises(ValueError, match="no preset named 'Nope'"):
        provision.run(args(web, forge, "--preset", "Nope"))
    with pytest.raises(ValueError, match="empty"):
        provision.run(args(web, forge, "--project-token-env", "NOT_SET_ANYWHERE"))
    with pytest.raises(ValueError, match="--project-token-env"):
        provision.run(args(web, forge, "--register-webhooks"))


def test_listing_errors_are_explained_and_personal_accounts_fall_back_to_users(web, forge):
    forge.responses.pop(("GET", "/api/v3/orgs/acme/repos"))
    with pytest.raises(ValueError, match="no organisation 'acme' visible"):
        provision.list_repos("github", "acme", forge.url)
    forge.responses[("GET", "/api/v3/users/acme/repos")] = [repo("mine")]
    assert [r["full_name"] for r in provision.list_repos("github", "acme", forge.url)] == ["acme/mine"]  # not an org: its user repos


def test_every_forge_lists_with_its_own_api_shape():
    f = MockForge()
    try:
        f.responses[("GET", "/api/v4/groups/g/projects")] = [{"path_with_namespace": "g/sub/a", "archived": False, "visibility": "private", "topics": ["t"]},
                                                               {"path_with_namespace": "g/b", "archived": True, "forked_from_project": {"id": 1}, "visibility": "public"}]
        assert provision.list_repos("gitlab", "g", f.url) == [
            {"full_name": "g/sub/a", "archived": False, "fork": False, "private": True, "topics": ["t"]},
            {"full_name": "g/b", "archived": True, "fork": True, "private": False, "topics": []}]
        f.responses[("GET", "/api/v1/orgs/o/repos")] = [{"full_name": "o/r", "private": False, "fork": False, "archived": False}]
        assert provision.list_repos("forgejo", "o", f.url)[0]["topics"] is None
        f.responses[("GET", "/2.0/repositories/w")] = {"values": [{"full_name": "w/r", "is_private": True, "parent": {"x": 1}}], "next": ""}
        assert provision.list_repos("bitbucket", "w", f.url) == [{"full_name": "w/r", "archived": False, "fork": True, "private": True, "topics": None}]
    finally:
        f.srv.shutdown()


def test_checklist_covers_each_forge_and_the_public_url():
    for name in provision.ADAPTERS:
        text = provision.checklist(name, "acme", "https://rrm.example.org", ["a", "b"], False)
        assert "https://rrm.example.org/hooks/<slug>" in text and "bot" in text.lower() and "Provisioned slugs: a, b" in text and "--public-url" not in text
    assert "--public-url" in provision.checklist("github", "acme", "", [], False)
    assert "Forgejo" in provision.checklist("forgejo", "acme", "https://x", [], False) and "ALLOWED_HOST_LIST" in provision.checklist("forgejo", "o", "https://x", [], False)
