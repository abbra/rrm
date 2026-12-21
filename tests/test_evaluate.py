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


def test_review_eval_scores_recall_precision_and_verdicts(capsys) -> None:
    from rrm.cli import main
    from rrm.web.evalreview import score

    cases = [{"id": "a", "verdict": "request_changes", "expect": [{"file": "x.py", "any": ["eval"]}, {"any": ["except"]}]}, {"id": "b", "expect": []}]
    F = lambda path, msg: type("F", (), {"file_path": path, "message": msg, "pattern_key": "k", "suggestion": ""})()  # noqa: E731
    r = score(cases, {"a": [F("x.py", "uses EVAL"), F("y.py", "noise")], "b": [F("z.py", "noise")]}, {"a": "comment", "b": "approve"})
    assert (r["recall"], r["precision"], r["verdict_accuracy"]) == (0.5, round(1 / 3, 3), 0.0)  # eval met, except not; 1 of 3 findings useful
    assert score(cases, {"a": [F("other.py", "eval")], "b": []}, {"a": "x", "b": "y"})["recall"] == 0.0  # right word, wrong file

    example = Path(__file__).parent.parent / "docs" / "examples" / "review-eval.json"
    assert main(["web", "eval-review", str(example)]) == 0
    assert "recall 1.0" in capsys.readouterr().out  # the heuristic reviewer catches eval and bare except
