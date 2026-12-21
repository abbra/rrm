from __future__ import annotations

from rrm.reviewer import merge_parsed, split_diff


def file_diff(name: str, lines: int) -> str:
    return f"diff --git a/{name} b/{name}\n--- a/{name}\n+++ b/{name}\n@@ -0,0 +1,{lines} @@\n" + "+x = 1\n" * lines


def test_split_keeps_files_whole_and_packs_them_under_the_limit() -> None:
    diff = file_diff("a.py", 30) + file_diff("b.py", 30) + file_diff("c.py", 30)
    parts = split_diff(diff, len(file_diff("a.py", 30)) * 2)
    assert len(parts) == 2 and "".join(parts) == diff
    assert all(p.startswith("diff --git") for p in parts)


def test_one_oversized_file_is_cut_at_line_breaks() -> None:
    diff = file_diff("big.py", 500)
    parts = split_diff(diff, 1000)
    assert len(parts) > 2 and all(len(p) <= 1000 for p in parts) and "".join(parts) == diff
    assert all(p.endswith("\n") for p in parts)


def test_merge_takes_the_worst_verdict_and_every_finding() -> None:
    m = merge_parsed([{"verdict": "approve", "summary": "A", "findings": [1]},
                      {"verdict": "request_changes", "summary": "B", "findings": [2], "contributor_observations": [{"x": 1}]},
                      {"verdict": "comment", "summary": "", "findings": []}])
    assert m == {"verdict": "request_changes", "summary": "A B", "findings": [1, 2], "contributor_observations": [{"x": 1}]}
