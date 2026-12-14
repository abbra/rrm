"""Forum and issue tracker ingestors (Discourse, GitHub Issues, Pagure, Bugzilla)."""

from __future__ import annotations

import json
import urllib.request
from pathlib import Path
from typing import Any

from ..models import ForumItem, ForumPost
from ..storage.forum_store import ForumStore
from ..topics import TopicClassifier


def _load_json_source(path_or_url: str | Path, headers: dict[str, str] | None = None) -> Any:
    s = str(path_or_url)
    if s.startswith("http://") or s.startswith("https://"):
        req = urllib.request.Request(s, headers=headers or {"User-Agent": "rrm/0.1"})
        with urllib.request.urlopen(req, timeout=30) as resp:
            return json.loads(resp.read().decode("utf-8"))
    return json.loads(Path(s).read_text(encoding="utf-8"))


def _parse_github_issues(raw: Any, classifier: TopicClassifier, origin_id: str) -> list[ForumItem]:
    items = raw if isinstance(raw, list) else raw.get("items", [raw])
    out: list[ForumItem] = []
    for it in items:
        labels = [
            (lbl["name"] if isinstance(lbl, dict) else str(lbl))
            for lbl in (it.get("labels") or [])
        ]
        title = str(it.get("title") or "")
        body = str(it.get("body") or "")
        posts = [
            ForumPost(
                post_id=str(c.get("id", idx)),
                author=str((c.get("user") or {}).get("login") if isinstance(c.get("user"), dict) else c.get("author", "")),
                created_at=str(c.get("created_at") or ""),
                body=str(c.get("body") or ""),
            )
            for idx, c in enumerate(it.get("comments_list") or it.get("comments_data") or [])
            if isinstance(c, dict)
        ]
        all_text = "\n".join([title, body] + [p.body for p in posts])
        topics = classifier.classify(text=all_text, labels=labels)
        user = it.get("user") or {}
        author = str(user.get("login") if isinstance(user, dict) else user or it.get("author") or "")
        out.append(
            ForumItem(
                source_kind="github_issue",
                external_id=str(it.get("number") or it.get("id")),
                title=title,
                author=author,
                status=str(it.get("state") or "open"),
                created_at=str(it.get("created_at") or ""),
                updated_at=str(it.get("updated_at") or it.get("created_at") or ""),
                url=str(it.get("html_url") or it.get("url") or ""),
                body=body,
                labels=labels,
                topics=topics,
                posts=posts,
                origin_id=origin_id,
            )
        )
    return out


def _parse_discourse(raw: Any, classifier: TopicClassifier, origin_id: str) -> list[ForumItem]:
    if isinstance(raw, dict) and "post_stream" in raw:
        raw_topics = [raw]
    elif isinstance(raw, dict) and "topic_list" in raw:
        raw_topics = raw["topic_list"].get("topics", [])
    elif isinstance(raw, list):
        raw_topics = raw
    else:
        raw_topics = [raw]

    out: list[ForumItem] = []
    for t in raw_topics:
        title = str(t.get("title") or t.get("fancy_title") or "")
        tags = [str(x) for x in (t.get("tags") or [])]
        raw_posts = (t.get("post_stream") or {}).get("posts") or t.get("posts") or []
        posts = [
            ForumPost(
                post_id=str(p.get("id", idx)),
                author=str(p.get("username") or p.get("author") or ""),
                created_at=str(p.get("created_at") or ""),
                body=str(p.get("raw") or p.get("cooked") or p.get("body") or ""),
            )
            for idx, p in enumerate(raw_posts)
        ]
        body = posts[0].body if posts else str(t.get("excerpt") or t.get("body") or "")
        follow_ups = posts[1:] if len(posts) > 1 else []
        all_text = "\n".join([title, body] + [p.body for p in follow_ups])
        topics = classifier.classify(text=all_text, labels=tags)
        out.append(
            ForumItem(
                source_kind="discourse",
                external_id=str(t.get("id")),
                title=title,
                author=str(t.get("last_poster_username") or (posts[0].author if posts else "")),
                status="closed" if t.get("closed") or t.get("archived") else "open",
                created_at=str(t.get("created_at") or ""),
                updated_at=str(t.get("bumped_at") or t.get("last_posted_at") or t.get("created_at") or ""),
                url=str(t.get("url") or ""),
                body=body,
                labels=tags,
                topics=topics,
                posts=follow_ups,
                origin_id=origin_id,
            )
        )
    return out


def _parse_pagure(raw: Any, classifier: TopicClassifier, origin_id: str) -> list[ForumItem]:
    items = raw.get("issues", [raw]) if isinstance(raw, dict) else raw
    out: list[ForumItem] = []
    for it in items:
        title = str(it.get("title") or "")
        body = str(it.get("content") or "")
        tags = [str(x) for x in (it.get("tags") or [])]
        posts = [
            ForumPost(
                post_id=str(c.get("id", idx)),
                author=str((c.get("user") or {}).get("name", "") if isinstance(c.get("user"), dict) else ""),
                created_at=str(c.get("date_created") or ""),
                body=str(c.get("comment") or ""),
            )
            for idx, c in enumerate(it.get("comments") or [])
        ]
        topics = classifier.classify(text="\n".join([title, body] + [p.body for p in posts]), labels=tags)
        user = it.get("user") or {}
        out.append(
            ForumItem(
                source_kind="pagure",
                external_id=str(it.get("id")),
                title=title,
                author=str(user.get("name") if isinstance(user, dict) else user),
                status=str(it.get("status") or "Open").lower(),
                created_at=str(it.get("date_created") or ""),
                updated_at=str(it.get("last_updated") or it.get("date_created") or ""),
                url=str(it.get("full_url") or ""),
                body=body,
                labels=tags,
                topics=topics,
                posts=posts,
                origin_id=origin_id,
            )
        )
    return out


def _parse_bugzilla(raw: Any, classifier: TopicClassifier, origin_id: str) -> list[ForumItem]:
    bugs = raw.get("bugs", [raw]) if isinstance(raw, dict) else raw
    out: list[ForumItem] = []
    for b in bugs:
        title = str(b.get("summary") or b.get("title") or "")
        comp = b.get("component")
        labels = [str(comp)] if isinstance(comp, str) else [str(c) for c in (comp or [])]
        labels.extend(str(k) for k in (b.get("keywords") or []))
        posts = [
            ForumPost(
                post_id=str(c.get("id", idx)),
                author=str(c.get("creator") or c.get("author") or ""),
                created_at=str(c.get("creation_time") or c.get("time") or ""),
                body=str(c.get("text") or ""),
            )
            for idx, c in enumerate(b.get("comments") or [])
        ]
        body = posts[0].body if posts else str(b.get("description") or "")
        follow_ups = posts[1:] if len(posts) > 1 else []
        topics = classifier.classify(text="\n".join([title, body] + [p.body for p in follow_ups]), labels=labels)
        out.append(
            ForumItem(
                source_kind="bugzilla",
                external_id=str(b.get("id")),
                title=title,
                author=str(b.get("creator") or ""),
                status=str(b.get("status") or "NEW").lower(),
                created_at=str(b.get("creation_time") or ""),
                updated_at=str(b.get("last_change_time") or b.get("creation_time") or ""),
                url=str(b.get("url") or ""),
                body=body,
                labels=labels,
                topics=topics,
                posts=follow_ups,
                origin_id=origin_id,
            )
        )
    return out


def _parse_gitlab_issues(raw: Any, classifier: TopicClassifier, origin_id: str) -> list[ForumItem]:
    items = raw if isinstance(raw, list) else [raw]
    out: list[ForumItem] = []
    for it in items:
        author = it.get("author") or {}
        labels = [str(l) for l in (it.get("labels") or [])]
        title = str(it.get("title") or "")
        body = str(it.get("description") or "")
        out.append(
            ForumItem(
                source_kind="gitlab_issue",
                external_id=str(it.get("iid") or it.get("id")),
                title=title,
                author=str(author.get("username") if isinstance(author, dict) else author),
                status=str(it.get("state") or "opened").lower(),
                created_at=str(it.get("created_at") or ""),
                updated_at=str(it.get("updated_at") or it.get("created_at") or ""),
                url=str(it.get("web_url") or ""),
                body=body,
                labels=labels,
                topics=classifier.classify(text=f"{title}\n{body}", labels=labels),
                origin_id=origin_id,
            )
        )
    return out


def _parse_forgejo_issues(raw: Any, classifier: TopicClassifier, origin_id: str) -> list[ForumItem]:
    items = raw if isinstance(raw, list) else [raw]
    out: list[ForumItem] = []
    for it in items:
        user = it.get("user") or {}
        labels = [
            (lbl["name"] if isinstance(lbl, dict) else str(lbl))
            for lbl in (it.get("labels") or [])
        ]
        title = str(it.get("title") or "")
        body = str(it.get("body") or "")
        out.append(
            ForumItem(
                source_kind="forgejo_issue",
                external_id=str(it.get("number") or it.get("id")),
                title=title,
                author=str(user.get("login") or user.get("username") if isinstance(user, dict) else user),
                status=str(it.get("state") or "open").lower(),
                created_at=str(it.get("created_at") or ""),
                updated_at=str(it.get("updated_at") or it.get("created_at") or ""),
                url=str(it.get("html_url") or it.get("url") or ""),
                body=body,
                labels=labels,
                topics=classifier.classify(text=f"{title}\n{body}", labels=labels),
                origin_id=origin_id,
            )
        )
    return out


def ingest_forum_source(
    source_kind: str,
    path_or_url: str | Path,
    store: ForumStore,
    classifier: TopicClassifier,
    *,
    headers: dict[str, str] | None = None,
) -> int:
    raw = _load_json_source(path_or_url, headers=headers)
    kind = source_kind.strip().lower()
    if kind in ("github", "github_issue", "github_issues"):
        items = _parse_github_issues(raw, classifier, store.origin_id)
    elif kind in ("gitlab", "gitlab_issue", "gitlab_issues"):
        items = _parse_gitlab_issues(raw, classifier, store.origin_id)
    elif kind in ("forgejo", "gitea", "forgejo_issue", "forgejo_issues"):
        items = _parse_forgejo_issues(raw, classifier, store.origin_id)
    elif kind == "discourse":
        items = _parse_discourse(raw, classifier, store.origin_id)
    elif kind == "pagure":
        items = _parse_pagure(raw, classifier, store.origin_id)
    elif kind == "bugzilla":
        items = _parse_bugzilla(raw, classifier, store.origin_id)
    else:
        raise ValueError(f"Unsupported forum source_kind: {source_kind!r}")
    return store.upsert_many(items)
