"""SQLite store for contributor identities and recurring review notes (contributors.db)."""

from __future__ import annotations

import json
import re
from typing import Any

from ..models import NOTE_STATUSES, ContributorNote, ContributorProfile, ReviewFinding
from .base import SQLiteBaseStore, utc_now_iso

SEVERITY_RANK = {"info": 1, "low": 2, "medium": 3, "high": 4, "critical": 5}


def normalize_contributor_id(email: str = "", name: str = "") -> str:
    if email and "@" in email:
        return email.strip().lower()
    cleaned = re.sub(r"[^a-z0-9._-]+", "-", (name or "unknown").strip().lower()).strip("-")
    return cleaned or "unknown"


class ContributorStore(SQLiteBaseStore):
    db_type = "contributors"

    def _init_schema(self) -> None:
        self.conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS contributors (
                contributor_id TEXT PRIMARY KEY,
                display_name TEXT NOT NULL,
                primary_email TEXT NOT NULL DEFAULT '',
                expertise_topics_json TEXT NOT NULL DEFAULT '[]',
                total_submissions INTEGER NOT NULL DEFAULT 0,
                total_findings INTEGER NOT NULL DEFAULT 0,
                origin_id TEXT NOT NULL DEFAULT '',
                updated_at TEXT NOT NULL DEFAULT ''
            );

            CREATE TABLE IF NOT EXISTS contributor_aliases (
                alias_type TEXT NOT NULL,
                alias_value TEXT NOT NULL,
                contributor_id TEXT NOT NULL,
                PRIMARY KEY (alias_type, alias_value),
                FOREIGN KEY (contributor_id) REFERENCES contributors(contributor_id) ON DELETE CASCADE
            );

            CREATE TABLE IF NOT EXISTS contributor_notes (
                contributor_id TEXT NOT NULL,
                pattern_key TEXT NOT NULL,
                category TEXT NOT NULL,
                summary TEXT NOT NULL,
                occurrences INTEGER NOT NULL DEFAULT 1,
                severity TEXT NOT NULL DEFAULT 'medium',
                status TEXT NOT NULL DEFAULT 'active',
                first_seen TEXT NOT NULL,
                last_seen TEXT NOT NULL,
                topics_json TEXT NOT NULL DEFAULT '[]',
                evidence_json TEXT NOT NULL DEFAULT '[]',
                origin_id TEXT NOT NULL DEFAULT '',
                updated_at TEXT NOT NULL DEFAULT '',
                PRIMARY KEY (contributor_id, pattern_key),
                FOREIGN KEY (contributor_id) REFERENCES contributors(contributor_id) ON DELETE CASCADE
            );

            CREATE INDEX IF NOT EXISTS idx_contrib_alias_cid ON contributor_aliases(contributor_id);
            CREATE INDEX IF NOT EXISTS idx_contrib_notes_status ON contributor_notes(contributor_id, status);
            """
        )

    def resolve_contributor_id(self, identifier: str, *, fallback_name: str = "") -> str:
        ident = identifier.strip().lower()
        if ident:
            row = self.conn.execute(
                "SELECT contributor_id FROM contributors WHERE contributor_id = ? OR LOWER(primary_email) = ?",
                (ident, ident),
            ).fetchone()
            if row:
                return str(row["contributor_id"])
            row = self.conn.execute(
                "SELECT contributor_id FROM contributor_aliases WHERE LOWER(alias_value) = ?",
                (ident,),
            ).fetchone()
            if row:
                return str(row["contributor_id"])
        if fallback_name:
            name_low = fallback_name.strip().lower()
            row = self.conn.execute(
                "SELECT contributor_id FROM contributor_aliases WHERE LOWER(alias_value) = ?",
                (name_low,),
            ).fetchone()
            if row:
                return str(row["contributor_id"])
            row = self.conn.execute(
                "SELECT contributor_id FROM contributors WHERE LOWER(display_name) = ?",
                (name_low,),
            ).fetchone()
            if row:
                return str(row["contributor_id"])
        return normalize_contributor_id(identifier if "@" in identifier else "", fallback_name or identifier)

    def ensure_contributor(
        self,
        *,
        email: str = "",
        name: str = "",
        contributor_id: str = "",
        extra_aliases: list[tuple[str, str]] | None = None,
    ) -> str:
        cid = contributor_id or self.resolve_contributor_id(email or name, fallback_name=name)
        display = name.strip() or (email.split("@")[0] if "@" in email else cid)
        primary_email = email.strip().lower()
        now = utc_now_iso()
        self.conn.execute(
            """
            INSERT INTO contributors(
                contributor_id, display_name, primary_email, origin_id, updated_at
            ) VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(contributor_id) DO UPDATE SET
                display_name = CASE WHEN excluded.display_name != '' THEN excluded.display_name ELSE contributors.display_name END,
                primary_email = CASE WHEN excluded.primary_email != '' THEN excluded.primary_email ELSE contributors.primary_email END,
                updated_at = excluded.updated_at
            """,
            (cid, display, primary_email, self.origin_id, now),
        )
        aliases: list[tuple[str, str]] = []
        if primary_email:
            aliases.append(("email", primary_email))
        if name.strip():
            aliases.append(("name", name.strip().lower()))
        if extra_aliases:
            aliases.extend((t, v.strip().lower()) for t, v in extra_aliases if v.strip())
        for atype, aval in aliases:
            self.conn.execute(
                "INSERT OR IGNORE INTO contributor_aliases(alias_type, alias_value, contributor_id) VALUES (?, ?, ?)",
                (atype, aval, cid),
            )
        self.touch_updated()
        self.conn.commit()
        return cid

    def add_alias(self, contributor_id: str, alias_type: str, alias_value: str) -> None:
        self.conn.execute(
            "INSERT OR REPLACE INTO contributor_aliases(alias_type, alias_value, contributor_id) VALUES (?, ?, ?)",
            (alias_type.strip().lower(), alias_value.strip().lower(), contributor_id),
        )
        self.touch_updated()
        self.conn.commit()

    def upsert_note(self, note: ContributorNote) -> None:
        now = utc_now_iso()
        existing = self.conn.execute(
            "SELECT * FROM contributor_notes WHERE contributor_id = ? AND pattern_key = ?",
            (note.contributor_id, note.pattern_key),
        ).fetchone()
        if existing:
            prev_ev = json.loads(existing["evidence_json"])
            ev_keys = {(e.get("submission_id"), e.get("finding_id")) for e in prev_ev}
            merged_ev = list(prev_ev)
            for e in note.evidence:
                k = (e.get("submission_id"), e.get("finding_id"))
                if k not in ev_keys:
                    merged_ev.append(e)
                    ev_keys.add(k)
            prev_topics = set(json.loads(existing["topics_json"]))
            merged_topics = sorted(prev_topics | set(note.topics))
            prev_sev = existing["severity"]
            new_sev = (
                note.severity
                if SEVERITY_RANK.get(note.severity, 0) >= SEVERITY_RANK.get(prev_sev, 0)
                else prev_sev
            )
            occurrences = max(int(existing["occurrences"]) + note.occurrences, len(merged_ev))
            first_seen = min(filter(None, [existing["first_seen"], note.first_seen or now]))
            last_seen = max(filter(None, [existing["last_seen"], note.last_seen or now]))
            summary = note.summary or existing["summary"]
            self.conn.execute(
                """
                UPDATE contributor_notes SET
                    category = ?,
                    summary = ?,
                    occurrences = ?,
                    severity = ?,
                    status = ?,
                    first_seen = ?,
                    last_seen = ?,
                    topics_json = ?,
                    evidence_json = ?,
                    origin_id = ?,
                    updated_at = ?
                WHERE contributor_id = ? AND pattern_key = ?
                """,
                (
                    note.category or existing["category"],
                    summary,
                    occurrences,
                    new_sev,
                    note.status or existing["status"],
                    first_seen,
                    last_seen,
                    json.dumps(merged_topics),
                    json.dumps(merged_ev[-20:]),
                    note.origin_id or self.origin_id,
                    now,
                    note.contributor_id,
                    note.pattern_key,
                ),
            )
        else:
            first = note.first_seen or now
            last = note.last_seen or now
            # shortcut: evidence is capped at the 20 most recent entries per note;
            # raise the cap if long-lived contributors accumulate more distinct findings.
            self.conn.execute(
                """
                INSERT INTO contributor_notes(
                    contributor_id, pattern_key, category, summary, occurrences,
                    severity, status, first_seen, last_seen, topics_json,
                    evidence_json, origin_id, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    note.contributor_id,
                    note.pattern_key,
                    note.category,
                    note.summary,
                    max(1, note.occurrences),
                    note.severity,
                    note.status,
                    first,
                    last,
                    json.dumps(sorted(set(note.topics))),
                    json.dumps(note.evidence[-20:]),
                    note.origin_id or self.origin_id,
                    now,
                ),
            )
        self.touch_updated()
        self.conn.commit()

    def record_review_outcome(
        self,
        *,
        author_email: str,
        author_name: str,
        submission_id: str,
        topics: list[str],
        findings: list[ReviewFinding],
        observations: list[dict[str, Any]] | None = None,
        already_reviewed: bool = False,
    ) -> str:
        cid = self.ensure_contributor(email=author_email, name=author_name)
        now = utc_now_iso()
        row = self.conn.execute(
            "SELECT expertise_topics_json, total_submissions, total_findings FROM contributors WHERE contributor_id = ?",
            (cid,),
        ).fetchone()
        existing_topics = set(json.loads(row["expertise_topics_json"])) if row else set()
        merged_topics = sorted(existing_topics | set(topics))
        # A re-review of the same submission must not inflate per-contributor totals;
        # notes below still merge so recurring patterns keep accumulating.
        total_sub = (int(row["total_submissions"]) if row else 0) + (0 if already_reviewed else 1)
        total_find = (int(row["total_findings"]) if row else 0) + (0 if already_reviewed else len(findings))
        self.conn.execute(
            """
            UPDATE contributors SET
                expertise_topics_json = ?,
                total_submissions = ?,
                total_findings = ?,
                updated_at = ?
            WHERE contributor_id = ?
            """,
            (json.dumps(merged_topics), total_sub, total_find, now, cid),
        )

        # Group findings by pattern_key so one submission counts once per pattern
        by_pattern: dict[str, list[ReviewFinding]] = {}
        for f in findings:
            if f.severity == "info":
                continue
            key = f.pattern_key.strip().lower() or f"{f.category}-issue"
            by_pattern.setdefault(key, []).append(f)

        for pattern_key, group in by_pattern.items():
            worst = max(group, key=lambda x: SEVERITY_RANK.get(x.severity, 0))
            evidence = [
                {
                    "submission_id": submission_id,
                    "finding_id": f.finding_id,
                    "file_path": f.file_path,
                    "line": f.line,
                    "date": now,
                }
                for f in group
            ]
            summary = worst.suggestion or worst.message
            self.upsert_note(
                ContributorNote(
                    contributor_id=cid,
                    pattern_key=pattern_key,
                    category=worst.category,
                    summary=summary,
                    occurrences=1,
                    severity=worst.severity,
                    status="active",
                    first_seen=now,
                    last_seen=now,
                    topics=topics,
                    evidence=evidence,
                    origin_id=self.origin_id,
                )
            )

        # Optional explicit observations emitted by the LLM
        for obs in observations or []:
            pkey = str(obs.get("pattern_key", "")).strip().lower()
            summary = str(obs.get("summary", "")).strip()
            if not pkey or not summary:
                continue
            self.upsert_note(
                ContributorNote(
                    contributor_id=cid,
                    pattern_key=pkey,
                    category=str(obs.get("category", "maintainability")),
                    summary=summary,
                    occurrences=1,
                    severity=str(obs.get("severity", "medium")),
                    status="active",
                    first_seen=now,
                    last_seen=now,
                    topics=topics,
                    evidence=[{"submission_id": submission_id, "date": now}],
                    origin_id=self.origin_id,
                )
            )

        self.touch_updated()
        self.conn.commit()
        return cid

    def set_note_status(self, contributor_id: str, pattern_key: str, status: str) -> bool:
        if status not in NOTE_STATUSES:
            raise ValueError(f"unknown note status: {status}")
        cur = self.conn.execute(
            "UPDATE contributor_notes SET status = ?, updated_at = ? "
            "WHERE contributor_id = ? AND pattern_key = ?",
            (status, utc_now_iso(), contributor_id, pattern_key),
        )
        self.touch_updated()
        self.conn.commit()
        return cur.rowcount > 0

    def get_profile(self, identifier: str, *, include_resolved: bool = False) -> ContributorProfile | None:
        cid = self.resolve_contributor_id(identifier)
        row = self.conn.execute(
            "SELECT * FROM contributors WHERE contributor_id = ?",
            (cid,),
        ).fetchone()
        if not row:
            return None
        aliases = [
            (r["alias_type"], r["alias_value"])
            for r in self.conn.execute(
                "SELECT alias_type, alias_value FROM contributor_aliases WHERE contributor_id = ?",
                (cid,),
            ).fetchall()
        ]
        note_sql = "SELECT * FROM contributor_notes WHERE contributor_id = ?"
        params: list[Any] = [cid]
        if not include_resolved:
            note_sql += " AND status = 'active'"
        note_sql += " ORDER BY occurrences DESC, last_seen DESC"
        note_rows = self.conn.execute(note_sql, params).fetchall()
        notes = [
            ContributorNote(
                contributor_id=r["contributor_id"],
                pattern_key=r["pattern_key"],
                category=r["category"],
                summary=r["summary"],
                occurrences=r["occurrences"],
                severity=r["severity"],
                status=r["status"],
                first_seen=r["first_seen"],
                last_seen=r["last_seen"],
                topics=json.loads(r["topics_json"]),
                evidence=json.loads(r["evidence_json"]),
                origin_id=r["origin_id"],
            )
            for r in note_rows
        ]
        return ContributorProfile(
            contributor_id=row["contributor_id"],
            display_name=row["display_name"],
            primary_email=row["primary_email"],
            aliases=aliases,
            expertise_topics=json.loads(row["expertise_topics_json"]),
            notes=notes,
            total_submissions=row["total_submissions"],
            total_findings=row["total_findings"],
            origin_id=row["origin_id"],
        )

    def list_contributors(self) -> list[ContributorProfile]:
        rows = self.conn.execute(
            "SELECT contributor_id FROM contributors ORDER BY total_submissions DESC, display_name ASC"
        ).fetchall()
        profiles: list[ContributorProfile] = []
        for r in rows:
            p = self.get_profile(r["contributor_id"])
            if p:
                profiles.append(p)
        return profiles
