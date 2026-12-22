"""Prometheus text exposition (format 0.0.4) for the web app. Gauges come from the DB at scrape time;
webhook counters live in memory (they restart from 0 with the process, which Prometheus handles)."""

from __future__ import annotations

import logging
import threading
import time
from collections import Counter
from datetime import datetime, timezone
from typing import Any

from .budget import check, cost as budget_cost, priced as budget_priced, today as budget_today, tokens_used

from .db import OUTBOX_STATUSES, WebDB

JOB_STATUSES = ("queued", "running", "done", "failed", "cancelled")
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


class Timings:
    """In-memory (count, seconds) sums for finished jobs and LLM calls; average = rate(sum)/rate(count)."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.jobs: dict[tuple[str, str, str], list[float]] = {}
        self.llm: dict[tuple[str, str], list[float]] = {}

    def _add(self, table: dict[Any, list[float]], key: Any, seconds: float) -> None:
        with self._lock:
            n = table.setdefault(key, [0, 0.0])
            n[0] += 1
            n[1] += seconds

    def job(self, project: str, kind: str, outcome: str, seconds: float) -> None:
        self._add(self.jobs, (project, kind, outcome), seconds)

    def llm_call(self, project: str, outcome: str, seconds: float) -> None:
        self._add(self.llm, (project, outcome), seconds)

    def snapshot(self) -> tuple[dict[tuple[str, str, str], list[float]], dict[tuple[str, str], list[float]]]:
        with self._lock:
            return {k: list(v) for k, v in self.jobs.items()}, {k: list(v) for k, v in self.llm.items()}


class TimedLLM:
    """Wraps an LLM client so every chat() call is counted and timed under `project`."""

    def __init__(self, inner: Any, timings: Timings, project: str, budget: tuple[Any, dict[str, Any]] | None = None) -> None:
        self._inner, self._timings, self._project, self._budget = inner, timings, project, budget

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)

    def chat(self, *args: Any, **kwargs: Any) -> Any:
        if self._budget:
            check(*self._budget)
        t0, outcome = time.monotonic(), "error"
        try:
            res = self._inner.chat(*args, **kwargs)
            outcome = "ok"
            if self._budget:
                    self._budget[0].usage_add(self._budget[1]["id"], *tokens_used(getattr(res, "raw", None)), model=str(getattr(self._inner, "model_name", "")))
            return res
        finally:
            took = time.monotonic() - t0
            self._timings.llm_call(self._project, outcome, took)
            logging.getLogger("rrm.web.llm").info("llm call %s in %.2fs", outcome, took)


def _esc(v: str) -> str:
    return v.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")


def _family(out: list[str], name: str, kind: str, help_: str, samples: list[tuple[dict[str, str], float]]) -> None:
    out += [f"# HELP {name} {help_}", f"# TYPE {name} {kind}"]
    for labels, value in samples:
        lbl = ",".join(f'{k}="{_esc(v)}"' for k, v in labels.items())
        out.append(f"{name}{{{lbl}}} {value:g}" if lbl else f"{name} {value:g}")


def render(db: WebDB, counters: WebhookCounters, timings: Timings | None = None) -> str:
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
    if timings:
        jobs, llm = timings.snapshot()
        for fam, help_, table, names in (
            ("rrm_job_duration_seconds", "Job runtime by project, kind and outcome since start.", jobs, ("project", "kind", "outcome")),
            ("rrm_llm_call_duration_seconds", "LLM chat calls by project and outcome since start.", llm, ("project", "outcome")),
        ):
            for suffix in ("count", "sum"):
                _family(out, f"{fam}_{suffix}", "counter", help_,
                        [(dict(zip(names, k)), v[0 if suffix == "count" else 1]) for k, v in sorted(table.items())])
    use = db.q("SELECT project_id, calls, tokens_in, tokens_out FROM llm_usage WHERE day = ?", (budget_today(),))
    _family(out, "rrm_llm_tokens_today", "gauge", "LLM tokens used today (UTC) by project and direction.",
            [({"project": slugs.get(u["project_id"], ""), "direction": d}, u[f"tokens_{d}"]) for u in use for d in ("in", "out")])
    priced = {p["id"]: p["policy"] for p in db.list_projects() if budget_priced(p["policy"])}
    _family(out, "rrm_llm_cost_today", "gauge", "LLM spend today (UTC) in the policy's price unit, for projects with prices set.",
            [({"project": slugs.get(u["project_id"], "")}, round(budget_cost(priced[u["project_id"]], u["tokens_in"], u["tokens_out"], db.usage_by_day(u["project_id"], budget_today()).get(budget_today(), ())), 6)) for u in use if u["project_id"] in priced])
    now = datetime.now(timezone.utc)
    pend = [(p["slug"], p["policy"]["sla_hours"], [r["created_at"] for r in db.q("SELECT created_at FROM outbox WHERE project_id=? AND status='pending'", (p["id"],))])
            for p in db.list_projects()]
    _family(out, "rrm_outbox_oldest_pending_age_seconds", "gauge", "Age of the oldest result waiting for a decision (0 when none).",
            [({"project": s}, max((now - datetime.fromisoformat(t)).total_seconds() for t in ts) if ts else 0) for s, _, ts in pend])
    _family(out, "rrm_outbox_sla_breached", "gauge", "Pending results older than the project's decision SLA.",
            [({"project": s}, sum(1 for t in ts if (now - datetime.fromisoformat(t)).total_seconds() > sla * 3600) if sla else 0) for s, sla, ts in pend])
    _family(out, "rrm_llm_calls_today", "gauge", "LLM calls made today (UTC) by project.",
            [({"project": slugs.get(u["project_id"], "")}, u["calls"]) for u in use])
    return "\n".join(out) + "\n"
