import json
from pathlib import Path

from rrm.web.evaluate import evaluate, run

EXAMPLE = Path(__file__).parent.parent / "docs" / "examples" / "dup-eval.json"


def test_threshold_trades_recall_for_precision() -> None:
    data = json.loads(EXAMPLE.read_text())
    assert evaluate(data, 0.3)["f1"] == 1.0
    strict = evaluate(data, 0.9)
    assert (strict["tp"], strict["fn"], strict["fp"]) == (0, 2, 0)  # nothing flagged: both duplicates missed


def test_wrong_original_counts_as_false_positive_and_miss() -> None:
    data = json.loads(EXAMPLE.read_text())
    data["labels"]["3"] = "2"  # truth says #3 duplicates #2, but its closest earlier issue is #1
    r = evaluate(data, 0.3)
    assert (r["tp"], r["fp"], r["fn"]) == (1, 1, 1)


def test_unrelated_issue_flagged_is_a_false_positive() -> None:
    data = json.loads(EXAMPLE.read_text())
    data["labels"]["3"] = None  # actually distinct, yet clearly similar to #1
    assert evaluate(data, 0.3)["fp"] == 1
    assert "best f1" in run(str(EXAMPLE), 0.6)
