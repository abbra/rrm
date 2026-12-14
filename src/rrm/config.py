"""Configuration management for Request Review Memory."""

from __future__ import annotations

import json
import socket
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


DB_FILENAMES = {
    "git": "git.db",
    "mailing_lists": "mailing_lists.db",
    "forums": "forums.db",
    "reviews": "reviews.db",
    "contributors": "contributors.db",
    "trends": "trends.db",
}


@dataclass
class TopicRule:
    topic: str
    path_prefixes: list[str] = field(default_factory=list)
    keywords: list[str] = field(default_factory=list)


@dataclass
class ForgeEndpoint:
    """Configures a forge for a specific role (e.g. 'issues' on Codeberg, 'prs' on GitHub)."""

    forge: str  # github | gh | gitlab | glab | forgejo | fj | gitea
    repo: str = ""
    host: str = ""
    remote: str = ""
    use_cli: bool = True


@dataclass
class RRMConfig:
    data_dir: Path
    project_id: str = "default"
    origin_id: str = ""
    topic_rules: list[TopicRule] = field(default_factory=list)
    shared_dbs: dict[str, list[str]] = field(default_factory=dict)
    forges: dict[str, ForgeEndpoint] = field(default_factory=dict)  # roles: 'issues', 'prs', 'default'

    def __post_init__(self) -> None:
        self.data_dir = Path(self.data_dir)
        if not self.origin_id:
            host = socket.gethostname().split(".")[0] or "local"
            self.origin_id = f"{host}-{uuid.uuid4().hex[:8]}"

    @property
    def config_path(self) -> Path:
        return self.data_dir / "config.json"

    def db_path(self, db_type: str) -> Path:
        if db_type not in DB_FILENAMES:
            raise ValueError(f"Unknown db_type: {db_type!r}")
        return self.data_dir / DB_FILENAMES[db_type]

    def extra_db_paths(self, db_type: str) -> list[Path]:
        return [Path(p) for p in self.shared_dbs.get(db_type, []) if Path(p).exists()]

    def get_forge(self, role: str) -> ForgeEndpoint | None:
        return self.forges.get(role) or self.forges.get("default")

    def save(self) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        payload: dict[str, Any] = {
            "project_id": self.project_id,
            "origin_id": self.origin_id,
            "topic_rules": [
                {
                    "topic": r.topic,
                    "path_prefixes": r.path_prefixes,
                    "keywords": r.keywords,
                }
                for r in self.topic_rules
            ],
            "shared_dbs": self.shared_dbs,
            "forges": {
                role: {
                    "forge": ep.forge,
                    "repo": ep.repo,
                    "host": ep.host,
                    "remote": ep.remote,
                    "use_cli": ep.use_cli,
                }
                for role, ep in self.forges.items()
            },
        }
        self.config_path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")

    @classmethod
    def load(cls, data_dir: str | Path) -> RRMConfig:
        d = Path(data_dir)
        cfg_file = d / "config.json"
        if not cfg_file.exists():
            return cls(data_dir=d)
        raw = json.loads(cfg_file.read_text(encoding="utf-8"))
        rules = [
            TopicRule(
                topic=r["topic"],
                path_prefixes=list(r.get("path_prefixes", [])),
                keywords=list(r.get("keywords", [])),
            )
            for r in raw.get("topic_rules", [])
        ]
        forges = {
            role: ForgeEndpoint(
                forge=str(ep["forge"]),
                repo=str(ep.get("repo", "")),
                host=str(ep.get("host", "")),
                remote=str(ep.get("remote", "")),
                use_cli=bool(ep.get("use_cli", True)),
            )
            for role, ep in (raw.get("forges") or {}).items()
            if isinstance(ep, dict) and ep.get("forge")
        }
        return cls(
            data_dir=d,
            project_id=raw.get("project_id", "default"),
            origin_id=raw.get("origin_id", ""),
            topic_rules=rules,
            shared_dbs={k: list(v) for k, v in raw.get("shared_dbs", {}).items()},
            forges=forges,
        )
