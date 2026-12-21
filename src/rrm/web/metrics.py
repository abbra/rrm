"""Prometheus text exposition (format 0.0.4) for the web app. Gauges come from the DB at scrape time;
webhook counters live in memory (they restart from 0 with the process, which Prometheus handles)."""

from __future__ import annotations

import threading
from collections import Counter
from datetime import datetime, timezone

from .db import OUTBOX_STATUSES, WebDB

JOB_STATUSES = ("queued", "running", "done", "failed")
WEBHOOK_OUTCOMES = ("queued", "ignored", "duplicate", "rejected")
CONTENT_TYPE = "text/plain; version=0.0.4; charset=utf-8"


class WebhookCounters:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._n: Counter[tuple[str, str]] = Counter()

    def inc(self, project: str, outcome: str) -> None:
        with self._lock:
            self._n[(project, outcome)] += 1

    def snapshot(self) -> dict[tuple[str, str], int]:
        with self._lock:
            return dict(self._n)


def _esc(v: str) -> str:
    return v.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")


def _family(out: list[str], name: str, kind: str, help_: str, samples: list[tuple[dict[str, str], float]]) -> None:
    out += [f"# HELP {name} {help_}", f"# TYPE {name} {kind}"]
    for labels, value in samples:
        lbl = ",".join(f'{k}="{_esc(v)}"' for k, v in labels.items())
        out.append(f"{name}{{{lbl}}} {value:g}" if lbl else f"{name} {value:g}")


def render(db: WebDB, counters: WebhookCounters) -> str:
    slugs = {p["id"]: p["slug"] for p in db.q("SELECT id, slug FROM projects ORDER BY id")}

    def grouped(table: str, statuses: tuple[str, ...]) -> list[tuple[dict[str, str], float]]:
        have = {(r["project_id"], r["status"]): r["n"]
                for r in db.q(f"SELECT project_id, status, COUNT(*) n FROM {table} GROUP BY project_id, status")}
        # every known status is emitted (0 when empty) so alerts and graphs do not see series appear and vanish
        return [({"project": slug, "status": st}, have.get((pid, st), 0)) for pid, slug in slugs.items() for st in statuses]

    out: list[str] = []
    _family(out, "rrm_projects", "gauge", "Tracked projects.", [({}, len(slugs))])
    _family(out, "rrm_jobs", "gauge", "Jobs by project and status.", grouped("jobs", JOB_STATUSES))
    _family(out, "rrm_queue_depth", "gauge", "Jobs waiting or running.", [({}, sum(
        r["n"] for r in db.q("SELECT COUNT(*) n FROM jobs WHERE status IN ('queued','running')")))])
    oldest = db.one("SELECT MIN(created_at) AS t FROM jobs WHERE status='queued'")
    age = 0.0
    if oldest and oldest["t"]:
        age = max(0.0, (datetime.now(timezone.utc) - datetime.fromisoformat(oldest["t"])).total_seconds())
    _family(out, "rrm_oldest_queued_job_age_seconds", "gauge", "Age of the oldest queued job (0 when none).", [({}, age)])
    _family(out, "rrm_outbox_items", "gauge", "Outbox items by project and status.", grouped("outbox", OUTBOX_STATUSES))
    seen = counters.snapshot()
    pairs = [(s, o) for s in slugs.values() for o in WEBHOOK_OUTCOMES]
    pairs += [k for k in seen if k not in pairs]  # e.g. a project deleted since the delivery
    _family(out, "rrm_webhook_deliveries_total", "counter", "Webhook deliveries by project and outcome since start.",
            [({"project": s, "outcome": o}, seen.get((s, o), 0)) for s, o in pairs])
    return "\n".join(out) + "\n"
