"""Advertised memory tool registry for LLM tool-calling and MCP integration."""

from __future__ import annotations

from dataclasses import asdict
from typing import Any, Callable

from .storage.sync import StoreBundle
from .trends import TrendAnalyzer


TOOL_DEFINITIONS: list[dict[str, Any]] = [
    {
        "name": "get_contributor_notes",
        "description": (
            "Fetch a contributor's profile and active recurring review notes "
            "(typical mistakes from previous submissions) by email, handle, or name."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "author": {"type": "string", "description": "Contributor email, username, or display name."},
                "include_resolved": {"type": "boolean", "description": "Include resolved notes.", "default": False},
            },
            "required": ["author"],
        },
    },
    {
        "name": "get_topic_trends",
        "description": (
            "Get recent trend metrics, hot files, common review patterns, and highlights "
            "for a project topic/subsystem."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "topic": {"type": "string", "description": "Topic or subsystem name (e.g. 'auth', 'storage')."},
                "window_days": {"type": "integer", "description": "Lookback window in days.", "default": 30},
            },
            "required": ["topic"],
        },
    },
    {
        "name": "get_project_trends",
        "description": "Get general project-wide activity trends, most active topics, and recent discussions.",
        "input_schema": {
            "type": "object",
            "properties": {
                "window_days": {"type": "integer", "description": "Lookback window in days.", "default": 30},
            },
        },
    },
    {
        "name": "search_git_history",
        "description": "Full-text search over ingested git commits (subjects, messages, touched files).",
        "input_schema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Keywords, symbol names, or file terms."},
                "path_prefix": {"type": "string", "description": "Optional file path prefix filter.", "default": ""},
                "limit": {"type": "integer", "description": "Max commits to return.", "default": 8},
            },
            "required": ["query"],
        },
    },
    {
        "name": "get_file_history",
        "description": "Return recent git commits that modified a specific file path.",
        "input_schema": {
            "type": "object",
            "properties": {
                "file_path": {"type": "string", "description": "Repository-relative file path."},
                "limit": {"type": "integer", "description": "Max commits to return.", "default": 10},
            },
            "required": ["file_path"],
        },
    },
    {
        "name": "search_mailing_lists",
        "description": "Search ingested mailing list discussions (RFCs, design debates, patch reviews).",
        "input_schema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Search keywords."},
                "list_name": {"type": "string", "description": "Optional mailing list name filter.", "default": ""},
                "limit": {"type": "integer", "description": "Max messages to return.", "default": 8},
            },
            "required": ["query"],
        },
    },
    {
        "name": "search_forums",
        "description": "Search ingested forum topics and issue tracker items (Discourse, GitHub, Pagure, Bugzilla).",
        "input_schema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Search keywords."},
                "source_kind": {"type": "string", "description": "Optional filter: discourse|github_issue|pagure|bugzilla.", "default": ""},
                "limit": {"type": "integer", "description": "Max items to return.", "default": 8},
            },
            "required": ["query"],
        },
    },
    {
        "name": "get_issue_by_id",
        "description": (
            "Look up a specific issue/ticket by its numeric ID across ingested issue trackers "
            "(useful in split-forge setups, e.g., looking up a Codeberg/Forgejo issue referenced by a GitHub PR)."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "issue_id": {"type": "string", "description": "Issue number/ID (e.g. '9876')."},
                "source_kind": {
                    "type": "string",
                    "description": "Optional filter: forgejo_issue|github_issue|gitlab_issue|pagure|bugzilla|discourse.",
                    "default": "",
                },
            },
            "required": ["issue_id"],
        },
    },
    {
        "name": "search_past_reviews",
        "description": "Search previous pull-request / patch reviews and their findings.",
        "input_schema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Search keywords, pattern keys, or file paths."},
                "author": {"type": "string", "description": "Optional contributor filter.", "default": ""},
                "limit": {"type": "integer", "description": "Max reviews to return.", "default": 8},
            },
            "required": ["query"],
        },
    },
]


class MemoryToolRegistry:
    """Executes advertised memory tools against a StoreBundle and exports LLM schemas."""

    def __init__(self, bundle: StoreBundle) -> None:
        self.bundle = bundle
        self._handlers: dict[str, Callable[[dict[str, Any]], Any]] = {
            "get_contributor_notes": self._get_contributor_notes,
            "get_topic_trends": self._get_topic_trends,
            "get_project_trends": self._get_project_trends,
            "search_git_history": self._search_git_history,
            "get_file_history": self._get_file_history,
            "search_mailing_lists": self._search_mailing_lists,
            "search_forums": self._search_forums,
            "get_issue_by_id": self._get_issue_by_id,
            "search_past_reviews": self._search_past_reviews,
        }

    def list_tools(self) -> list[dict[str, Any]]:
        return list(TOOL_DEFINITIONS)

    def openai_schemas(self) -> list[dict[str, Any]]:
        return [
            {
                "type": "function",
                "function": {
                    "name": t["name"],
                    "description": t["description"],
                    "parameters": t["input_schema"],
                },
            }
            for t in TOOL_DEFINITIONS
        ]

    def anthropic_schemas(self) -> list[dict[str, Any]]:
        return [
            {
                "name": t["name"],
                "description": t["description"],
                "input_schema": t["input_schema"],
            }
            for t in TOOL_DEFINITIONS
        ]

    def mcp_schemas(self) -> list[dict[str, Any]]:
        return [
            {
                "name": t["name"],
                "description": t["description"],
                "inputSchema": t["input_schema"],
            }
            for t in TOOL_DEFINITIONS
        ]

    def execute(self, name: str, arguments: dict[str, Any] | None = None) -> dict[str, Any]:
        handler = self._handlers.get(name)
        if not handler:
            return {"error": f"Unknown tool: {name}"}
        try:
            return {"ok": True, "result": handler(arguments or {})}
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": str(exc)}

    def _get_contributor_notes(self, args: dict[str, Any]) -> Any:
        author = str(args.get("author", "")).strip()
        include_resolved = bool(args.get("include_resolved", False))
        profile = self.bundle.contributors.get_profile(author, include_resolved=include_resolved)
        if not profile:
            return {"found": False, "author": author, "notes": []}
        return {"found": True, "profile": asdict(profile)}

    def _get_topic_trends(self, args: dict[str, Any]) -> Any:
        topic = str(args.get("topic", "")).strip().lower()
        window_days = int(args.get("window_days", 30))
        tt = self.bundle.trends.get_topic_trend(topic, window_days)
        if tt is None:
            TrendAnalyzer(self.bundle).compute_and_save(window_days=window_days)
            tt = self.bundle.trends.get_topic_trend(topic, window_days)
        return asdict(tt) if tt else {"found": False, "topic": topic, "window_days": window_days}

    def _get_project_trends(self, args: dict[str, Any]) -> Any:
        window_days = int(args.get("window_days", 30))
        pt = self.bundle.trends.get_project_trend(window_days)
        if pt is None:
            pt, _ = TrendAnalyzer(self.bundle).compute_and_save(window_days=window_days)
        return asdict(pt)

    def _search_git_history(self, args: dict[str, Any]) -> Any:
        commits = self.bundle.git.search(
            str(args.get("query", "")),
            path_prefix=str(args.get("path_prefix", "")),
            limit=int(args.get("limit", 8)),
        )
        return [
            {
                "sha": c.sha[:12],
                "author": f"{c.author_name} <{c.author_email}>",
                "date": c.authored_at,
                "subject": c.subject,
                "body": c.body[:400],
                "files": c.files[:10],
                "topics": c.topics,
            }
            for c in commits
        ]

    def _get_file_history(self, args: dict[str, Any]) -> Any:
        commits = self.bundle.git.file_history(
            str(args.get("file_path", "")),
            limit=int(args.get("limit", 10)),
        )
        return [
            {
                "sha": c.sha[:12],
                "author": f"{c.author_name} <{c.author_email}>",
                "date": c.authored_at,
                "subject": c.subject,
                "topics": c.topics,
            }
            for c in commits
        ]

    def _search_mailing_lists(self, args: dict[str, Any]) -> Any:
        msgs = self.bundle.mailing_lists.search(
            str(args.get("query", "")),
            list_name=str(args.get("list_name", "")),
            limit=int(args.get("limit", 8)),
        )
        return [
            {
                "message_id": m.message_id,
                "list_name": m.list_name,
                "date": m.sent_at,
                "sender": f"{m.sender_name} <{m.sender_email}>",
                "subject": m.subject,
                "body": m.body[:600],
                "topics": m.topics,
            }
            for m in msgs
        ]

    def _search_forums(self, args: dict[str, Any]) -> Any:
        items = self.bundle.forums.search(
            str(args.get("query", "")),
            source_kind=str(args.get("source_kind", "")),
            limit=int(args.get("limit", 8)),
        )
        return [
            {
                "source_kind": fi.source_kind,
                "external_id": fi.external_id,
                "status": fi.status,
                "title": fi.title,
                "author": fi.author,
                "updated_at": fi.updated_at,
                "url": fi.url,
                "body": fi.body[:600],
                "topics": fi.topics,
                "posts_count": len(fi.posts),
            }
            for fi in items
        ]

    def _get_issue_by_id(self, args: dict[str, Any]) -> Any:
        issue_id = str(args.get("issue_id", "")).strip().lstrip("#")
        source_kind = str(args.get("source_kind", "")).strip()
        items = self.bundle.forums.get_by_external_ids([issue_id], source_kind=source_kind)
        return [
            {
                "source_kind": fi.source_kind,
                "external_id": fi.external_id,
                "status": fi.status,
                "title": fi.title,
                "author": fi.author,
                "updated_at": fi.updated_at,
                "url": fi.url,
                "body": fi.body[:1200],
                "labels": fi.labels,
                "topics": fi.topics,
                "posts": [
                    {"author": p.author, "created_at": p.created_at, "body": p.body[:400]}
                    for p in fi.posts[:5]
                ],
            }
            for fi in items
        ]

    def _search_past_reviews(self, args: dict[str, Any]) -> Any:
        reviews = self.bundle.reviews.search(
            str(args.get("query", "")),
            author=str(args.get("author", "")),
            limit=int(args.get("limit", 8)),
        )
        return [
            {
                "review_id": r["review_id"],
                "submission_id": r["submission_id"],
                "title": r["submission_title"],
                "author": f"{r['author_name']} <{r['author_email']}>",
                "created_at": r["created_at"],
                "verdict": r["verdict"],
                "summary": r["summary"],
                "findings": [
                    {
                        "severity": f.severity,
                        "category": f.category,
                        "pattern_key": f.pattern_key,
                        "file_path": f.file_path,
                        "line": f.line,
                        "message": f.message,
                        "suggestion": f.suggestion,
                    }
                    for f in r["findings"]
                ],
            }
            for r in reviews
        ]
