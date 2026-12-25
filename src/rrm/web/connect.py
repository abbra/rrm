"""What a project connects to: its memory on disk, its forge, its issue tracker and its model.

Callers use these as `connect.project_adapter(...)`, so a test replaces the forge in one place.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from ..config import RRMConfig
from ..forges import ForgeAdapter, create_forge_adapter
from ..llm import create_llm_client
from .github_app import installation_token


def project_config(root: Path, project: dict[str, Any]) -> RRMConfig:
    cfg = RRMConfig.load(root / "projects" / project["slug"])
    cfg.project_id = project["slug"]
    if not cfg.config_path.exists():
        cfg.origin_id = f"web-{project['slug']}"
        cfg.save()
    return cfg


def project_adapter(project: dict[str, Any]) -> ForgeAdapter:
    # shortcut: REST only (use_cli=False) so the server never depends on gh/glab/fj login state.
    token = installation_token(project) if project["llm"].get("github_app") else project["token"]
    adapter = create_forge_adapter(project["forge"], repo=project["repo"], host=project["host"], token=token, use_cli=False)
    adapter.private = False if project["host_guarded"] else None
    return adapter


def issue_view(project: dict[str, Any]) -> dict[str, Any]:
    """The project as seen by its issue tracker: itself, or (split projects) a copy pointing at the tracker's forge."""
    tr = project.get("tracker")
    if not tr:
        return project
    return {**project, "forge": tr["forge"], "repo": tr["repo"], "host": tr["host"], "token": tr["token"], "host_guarded": bool(tr.get("guarded")),
            "llm": {**project["llm"], "github_app": None}}  # an installation token belongs to the PR forge


def issue_adapter(project: dict[str, Any]) -> ForgeAdapter:
    return project_adapter(issue_view(project))


def project_llm(project: dict[str, Any], model: str = ""):
    llm = project["llm"]
    return create_llm_client(llm["provider"], model=model or llm["model"], api_key=llm["api_key"], base_url=llm["base_url"],
                             private=not llm.get("guarded"))
