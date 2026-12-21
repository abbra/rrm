"""Score the PR reviewer against labelled diffs, so a prompt, guideline or model change can be compared before it ships.

Dataset (JSON): {"cases": [{"id", "title", "description", "diff", "verdict": "request_changes" (optional),
                            "expect": [{"file": "a.py" (optional), "any": ["eval", "injection"]}]}]}
An expectation is met when some finding (in that file, if given) mentions one of the words in its message, pattern key or suggestion.
A finding is "useful" when it meets some expectation; precision is useful findings over all findings, so a clean diff
(empty `expect`) that draws findings lowers precision.
"""

from __future__ import annotations

import json
import tempfile
from pathlib import Path
from typing import Any

from ..config import RRMConfig
from ..llm import create_llm_client
from ..reviewer import ReviewEngine
from ..storage.sync import StoreBundle
from ..ingestors import parse_diff_submission
from ..topics import TopicClassifier


def _met(exp: dict[str, Any], f: Any) -> bool:
    if exp.get("file") and f.file_path != exp["file"]:
        return False
    text = f"{f.message} {f.pattern_key} {f.suggestion}".lower()
    return any(str(w).lower() in text for w in exp.get("any") or [])


def score(cases: list[dict[str, Any]], findings_by_case: dict[str, list[Any]], verdicts: dict[str, str]) -> dict[str, Any]:
    expected = met = total = useful = vd = vn = 0
    rows = []
    for case in cases:
        found = findings_by_case[case["id"]]
        exps = case.get("expect") or []
        hit = [any(_met(e, f) for f in found) for e in exps]
        good = sum(any(_met(e, f) for e in exps) for f in found)
        expected, met, total, useful = expected + len(exps), met + sum(hit), total + len(found), useful + good
        if case.get("verdict"):
            vn, vd = vn + 1, vd + (verdicts[case["id"]] == case["verdict"])
        rows.append({"id": case["id"], "met": sum(hit), "expected": len(exps), "findings": len(found), "useful": good, "verdict": verdicts[case["id"]]})
    return {"recall": round(met / expected, 3) if expected else 1.0, "precision": round(useful / total, 3) if total else 1.0,
            "verdict_accuracy": round(vd / vn, 3) if vn else None, "cases": rows}


def run(path: str, provider: str, model: str = "", api_key: str = "", base_url: str = "", guidelines: str = "") -> str:
    cases = json.loads(Path(path).read_text())["cases"]
    client = create_llm_client(provider, model=model, api_key=api_key, base_url=base_url)
    classifier, found, verdicts = TopicClassifier(), {}, {}
    with tempfile.TemporaryDirectory() as tmp, StoreBundle(RRMConfig(data_dir=Path(tmp), project_id="eval")) as bundle:
        engine = ReviewEngine(bundle, client)
        for c in cases:
            sub = parse_diff_submission(c["diff"], classifier, title=c.get("title", ""), author_name="eval", author_email="eval@example.com",
                                        description=c.get("description", ""), submission_id=f"eval-{c['id']}")
            rec = engine.review(sub, mode="context", persist=False, guidelines=guidelines)
            found[c["id"]], verdicts[c["id"]] = rec.findings, rec.verdict
    r = score(cases, found, verdicts)
    lines = [f"{len(cases)} cases; recall {r['recall']}, precision {r['precision']}, verdict accuracy {r['verdict_accuracy']}", "case  met/expected  useful/findings  verdict"]
    lines += [f"{c['id']}  {c['met']}/{c['expected']}  {c['useful']}/{c['findings']}  {c['verdict']}" for c in r["cases"]]
    return "\n".join(lines)
