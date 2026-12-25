"""Core domain models for Request Review Memory."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

FINDING_STATUSES = ("open", "acknowledged", "fixed", "wontfix", "dismissed")
NOTE_STATUSES = ("active", "resolved")


@dataclass
class CommitRecord:
    sha: str
    author_name: str
    author_email: str
    authored_at: str  # ISO-8601 UTC
    subject: str
    body: str = ""
    files: list[str] = field(default_factory=list)
    insertions: int = 0
    deletions: int = 0
    topics: list[str] = field(default_factory=list)
    branch: str = ""
    origin_id: str = ""


@dataclass
class MailingListMessage:
    message_id: str
    list_name: str
    subject: str
    sender_name: str
    sender_email: str
    sent_at: str  # ISO-8601 UTC
    body: str
    in_reply_to: str = ""
    thread_id: str = ""
    references: list[str] = field(default_factory=list)
    topics: list[str] = field(default_factory=list)
    origin_id: str = ""


@dataclass
class ForumPost:
    post_id: str
    author: str
    created_at: str
    body: str


@dataclass
class ForumItem:
    source_kind: str  # discourse | github_issue | pagure | bugzilla | generic
    external_id: str
    title: str
    author: str
    status: str  # open | closed | merged | resolved
    created_at: str
    updated_at: str
    url: str = ""
    body: str = ""
    labels: list[str] = field(default_factory=list)
    topics: list[str] = field(default_factory=list)
    posts: list[ForumPost] = field(default_factory=list)
    origin_id: str = ""


@dataclass
class Submission:
    submission_id: str
    source_kind: str  # diff | format_patch | git_range | github_pr
    title: str
    author_name: str
    author_email: str
    created_at: str
    diff_text: str
    description: str = ""
    files_changed: list[str] = field(default_factory=list)
    topics: list[str] = field(default_factory=list)
    url: str = ""
    base_ref: str = ""
    head_ref: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)
    origin_id: str = ""


@dataclass
class ReviewFinding:
    finding_id: str
    submission_id: str
    review_id: str
    severity: str  # critical | high | medium | low | info
    category: str  # correctness | security | testing | style | performance | maintainability | docs | architecture
    pattern_key: str
    file_path: str
    line: int | None
    message: str
    suggestion: str = ""
    evidence_refs: list[str] = field(default_factory=list)
    status: str = "open"  # one of FINDING_STATUSES
    origin_id: str = ""


@dataclass
class ReviewRecord:
    review_id: str
    submission_id: str
    created_at: str
    model: str
    mode: str  # context | tools | hybrid
    summary: str
    verdict: str  # approve | comment | request_changes
    findings: list[ReviewFinding] = field(default_factory=list)
    contributor_observations: list[dict[str, Any]] = field(default_factory=list)
    raw_response: str = ""
    origin_id: str = ""


@dataclass
class ContributorNote:
    contributor_id: str
    pattern_key: str
    category: str
    summary: str
    occurrences: int = 1
    severity: str = "medium"
    status: str = "active"  # one of NOTE_STATUSES
    first_seen: str = ""
    last_seen: str = ""
    topics: list[str] = field(default_factory=list)
    evidence: list[dict[str, Any]] = field(default_factory=list)
    origin_id: str = ""


@dataclass
class ContributorProfile:
    contributor_id: str
    display_name: str
    primary_email: str = ""
    aliases: list[tuple[str, str]] = field(default_factory=list)  # (alias_type, alias_value)
    expertise_topics: list[str] = field(default_factory=list)
    notes: list[ContributorNote] = field(default_factory=list)
    total_submissions: int = 0
    total_findings: int = 0
    origin_id: str = ""


@dataclass
class TopicTrend:
    topic: str
    window_days: int
    computed_at: str
    commit_count: int = 0
    ml_message_count: int = 0
    forum_item_count: int = 0
    review_count: int = 0
    finding_count: int = 0
    hot_files: list[str] = field(default_factory=list)
    top_contributors: list[str] = field(default_factory=list)
    common_finding_patterns: list[dict[str, Any]] = field(default_factory=list)
    recent_highlights: list[dict[str, Any]] = field(default_factory=list)
    summary: str = ""
    origin_id: str = ""


@dataclass
class ProjectTrend:
    window_days: int
    computed_at: str
    total_commits: int = 0
    total_ml_messages: int = 0
    total_forum_items: int = 0
    total_reviews: int = 0
    active_topics: list[dict[str, Any]] = field(default_factory=list)
    top_finding_categories: list[dict[str, Any]] = field(default_factory=list)
    recent_discussions: list[dict[str, Any]] = field(default_factory=list)
    summary: str = ""
    origin_id: str = ""
