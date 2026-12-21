from rrm.web.tuning import tune


def row(score, status, dup, verdict=None, auto=False):
    return {"auto": auto, "status": status, "confidence": score, "duplicate_of": dup,
            "verdict": verdict or ("duplicate" if dup else "ok"), "detail": {"candidates": []}}


def test_threshold_moves_above_dropped_false_positives() -> None:
    rows = [row(s, "published", "1") for s in (0.9, 0.85, 0.8, 0.75)] + [row(s, "dropped", "", "duplicate") for s in (0.62, 0.65, 0.7)]
    rows += [row(0.3, "published", "")] * 3
    out = tune(rows, 0.6)
    assert out["samples"] == 10 and out["suggested"] == 0.75
    best = next(x for x in out["sweep"] if x["threshold"] == 0.75)
    assert best["precision"] == 1.0 and best["recall"] == 1.0


def test_no_suggestion_without_enough_or_mixed_samples() -> None:
    assert tune([row(0.9, "published", "1")] * 3, 0.6)["suggested"] is None
    assert tune([row(0.9, "published", "1")] * 12, 0.6)["suggested"] is None  # no negatives to learn from


def test_auto_published_and_dropped_non_duplicates_carry_no_verdict() -> None:
    assert tune([row(0.9, "published", "1", auto=True), row(0.2, "dropped", "", "ok")], 0.6)["samples"] == 0
