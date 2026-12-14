"""Tests for MemoryToolRegistry, MCP stdio JSON-RPC server, and CLI commands."""

from __future__ import annotations

import io
import json
from pathlib import Path

from rrm.cli import main
from rrm.config import RRMConfig
from rrm.mcp_server import serve_stdio
from rrm.models import ContributorNote
from rrm.storage import StoreBundle
from rrm.tools import MemoryToolRegistry


def test_tools_and_mcp_stdio(tmp_path: Path) -> None:
    cfg = RRMConfig(data_dir=tmp_path / "rrm", project_id="mcp-demo")
    with StoreBundle(cfg) as bundle:
        cid = bundle.contributors.ensure_contributor(email="dev@example.com", name="Dev")
        bundle.contributors.upsert_note(
            ContributorNote(
                contributor_id=cid,
                pattern_key="missing-error-handling",
                category="correctness",
                summary="Check return values on I/O calls",
                severity="high",
            )
        )
        reg = MemoryToolRegistry(bundle)
        assert len(reg.openai_schemas()) == 9
        assert len(reg.anthropic_schemas()) == 9
        assert len(reg.mcp_schemas()) == 9

        # Exercise MCP stdio protocol
        requests = [
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {"name": "get_contributor_notes", "arguments": {"author": "dev@example.com"}},
            },
        ]
        in_buf = io.StringIO("\n".join(json.dumps(r) for r in requests) + "\n")
        out_buf = io.StringIO()
        serve_stdio(reg, in_stream=in_buf, out_stream=out_buf)

        responses = [json.loads(line) for line in out_buf.getvalue().splitlines() if line.strip()]
        assert len(responses) == 3
        assert responses[0]["result"]["serverInfo"]["name"] == "request-review-memory"
        assert len(responses[1]["result"]["tools"]) == 9
        tool_payload = json.loads(responses[2]["result"]["content"][0]["text"])
        assert tool_payload["ok"] is True
        assert tool_payload["result"]["found"] is True
        assert tool_payload["result"]["profile"]["notes"][0]["pattern_key"] == "missing-error-handling"


def test_cli_end_to_end(tmp_path: Path, capsys) -> None:
    data_dir = str(tmp_path / "rrm_cli")
    assert main(["--data-dir", data_dir, "init", "--project-id", "cli-proj"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["project_id"] == "cli-proj"

    assert (
        main(
            [
                "--data-dir",
                data_dir,
                "contributors",
                "add-note",
                "--email",
                "jane@example.com",
                "--name",
                "Jane",
                "--pattern",
                "sql-string-interpolation",
                "--category",
                "security",
                "--severity",
                "critical",
                "--summary",
                "Always use bound SQL parameters",
            ]
        )
        == 0
    )
    capsys.readouterr()

    diff_file = tmp_path / "change.diff"
    diff_file.write_text(
        "diff --git a/src/db/query.py b/src/db/query.py\n"
        "+++ b/src/db/query.py\n"
        '+q = f"SELECT * FROM users WHERE id = {uid}"\n',
        encoding="utf-8",
    )

    assert (
        main(
            [
                "--data-dir",
                data_dir,
                "context",
                "--diff",
                str(diff_file),
                "--author-email",
                "jane@example.com",
                "--author-name",
                "Jane",
            ]
        )
        == 0
    )
    ctx_out = capsys.readouterr().out
    assert "sql-string-interpolation" in ctx_out
    assert "Always use bound SQL parameters" in ctx_out

    assert (
        main(
            [
                "--data-dir",
                data_dir,
                "review",
                "--diff",
                str(diff_file),
                "--author-email",
                "jane@example.com",
                "--author-name",
                "Jane",
                "--provider",
                "heuristic",
                "--mode",
                "hybrid",
                "--json",
            ]
        )
        == 0
    )
    rev_out = json.loads(capsys.readouterr().out)
    assert rev_out["verdict"] == "request_changes"
    assert any(f["pattern_key"] == "sql-string-interpolation" for f in rev_out["findings"])

    assert main(["--data-dir", data_dir, "tools", "list", "--schema", "openai"]) == 0
    tools_out = json.loads(capsys.readouterr().out)
    assert len(tools_out) == 9
