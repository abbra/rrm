"""Erase one person from a project: its memory stores and the web app's stored copies."""
from __future__ import annotations

import re
from typing import Any

from ..storage.sync import StoreBundle

MASK = "erased"


def _redactor(identifier: str):
    pat = re.compile(re.escape(identifier), re.I)
    return lambda text: pat.sub(MASK, text)


def erase_in_memory(bundle: StoreBundle, identifier: str, delete_content: bool) -> dict[str, int]:
    """`identifier` is a login, name or e-mail address, matched case-insensitively and exactly."""
    ident, red = identifier.strip().lower(), _redactor(identifier.strip())
    n: dict[str, int] = {}

    def run(store: Any, key: str, sql: str, params: tuple) -> None:
        n[key] = n.get(key, 0) + store.conn.execute(sql, params).rowcount
        store.conn.commit()

    rv, fm, git, ml, ct = bundle.reviews, bundle.forums, bundle.git, bundle.mailing_lists, bundle.contributors
    if delete_content:
        run(rv, "submissions", "DELETE FROM submissions WHERE lower(author_name)=? OR lower(author_email)=?", (ident, ident))
        run(fm, "forum_items", "DELETE FROM forum_items WHERE lower(author)=?", (ident,))
        run(git, "commits", "DELETE FROM commits WHERE lower(author_name)=? OR lower(author_email)=?", (ident, ident))
        run(ml, "messages", "DELETE FROM messages WHERE lower(sender_name)=? OR lower(sender_email)=?", (ident, ident))
    else:
        run(rv, "submissions", f"UPDATE submissions SET author_name='{MASK}', author_email='' "
            "WHERE lower(author_name)=? OR lower(author_email)=?", (ident, ident))
        run(fm, "forum_items", f"UPDATE forum_items SET author='{MASK}' WHERE lower(author)=?", (ident,))
        run(git, "commits", f"UPDATE commits SET author_name='{MASK}', author_email='' "
            "WHERE lower(author_name)=? OR lower(author_email)=?", (ident, ident))
        run(ml, "messages", f"UPDATE messages SET sender_name='{MASK}', sender_email='' "
            "WHERE lower(sender_name)=? OR lower(sender_email)=?", (ident, ident))
    # mentions inside forum threads
    for row in fm.conn.execute("SELECT item_key, body, posts_json FROM forum_items WHERE lower(body||posts_json) LIKE ?",
                               (f"%{ident}%",)).fetchall():
        fm.conn.execute("UPDATE forum_items SET body=?, posts_json=? WHERE item_key=?", (red(row["body"]), red(row["posts_json"]), row["item_key"]))
        n["forum_mentions"] = n.get("forum_mentions", 0) + 1
    fm.conn.commit()
    ids = [r[0] for r in ct.conn.execute(
        "SELECT contributor_id FROM contributors WHERE lower(display_name)=? OR lower(primary_email)=? "
        "UNION SELECT contributor_id FROM contributor_aliases WHERE lower(alias_value)=?", (ident, ident, ident))]
    for cid in ids:
        run(ct, "contributors", "DELETE FROM contributors WHERE contributor_id=?", (cid,))  # aliases and notes cascade
    return n


def erase_in_web(db: Any, project_id: int, identifier: str) -> dict[str, int]:
    """Drop stored webhook payloads that name the person and redact them from queued text."""
    ident, red = identifier.strip().lower(), _redactor(identifier.strip())
    n = {"deliveries": 0, "outbox": 0, "jobs": 0}
    for row in db.q("SELECT id, payload FROM deliveries WHERE project_id=? AND payload IS NOT NULL", (project_id,)):
        if ident.encode() in bytes(row["payload"]).lower():
            n["deliveries"] += db.x("DELETE FROM deliveries WHERE id=?", (row["id"],)).rowcount
    for row in db.q("SELECT id, target_title, body, detail_json FROM outbox WHERE project_id=?", (project_id,)):
        if ident in (row["target_title"] + row["body"] + row["detail_json"]).lower():
            db.x("UPDATE outbox SET target_title=?, body=?, detail_json=? WHERE id=?",
                 (red(row["target_title"]), red(row["body"]), red(row["detail_json"]), row["id"]))
            n["outbox"] += 1
    for row in db.q("SELECT id, payload_json FROM jobs WHERE project_id=?", (project_id,)):
        if ident in row["payload_json"].lower():
            db.x("UPDATE jobs SET payload_json=? WHERE id=?", (red(row["payload_json"]), row["id"]))
            n["jobs"] += 1
    return n
