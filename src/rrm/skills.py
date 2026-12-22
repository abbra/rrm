"""Review skills in the taba layout: `<dir>/<name>/SKILL.md` (frontmatter + prompt) and `<dir>/<name>/scripts/*`.

A skill's body replaces a reviewer lens's system prompt; its executable scripts become model tools
(`run_<skill>_<script>`, one string argument fed on stdin) and any script can run as a *preflight* before the
first model round, its output given to the model as ground truth. Skill scripts are trusted, admin-installed code:
untrusted pull-request content may only reach them as data (the diff file, the stdin argument).
"""

from __future__ import annotations

import os
import re
import signal
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

NAME_RE = re.compile(r"[a-z0-9-]{1,64}")
TOOL_RE = re.compile(r"[a-zA-Z0-9_-]{1,64}")
OUTPUT_CAP = 16 * 1024
MAX_TOOL_CALLS = 24  # per lens run, as in taba


@dataclass
class Skill:
    name: str
    description: str
    prompt: str
    path: Path
    scripts: dict[str, Path] = field(default_factory=dict)  # tool name -> executable file
    files: dict[str, Path] = field(default_factory=dict)  # file name and stem -> any regular file (preflight)

    def tool_defs(self) -> list[dict[str, Any]]:
        return [{"name": tool, "description": f"Run the {self.name} skill script {p.name}. {self.description}"[:500],
                 "input_schema": {"type": "object", "properties": {"args": {"type": "string", "description": "Text passed to the script on stdin."}}}}
                for tool, p in self.scripts.items()]

    def resolve_preflight(self, entry: str) -> tuple[Path, str]:
        """`name [args]` -> (script file, stdin text); the name is a file name or stem under scripts/."""
        name, _, args = entry.strip().partition(" ")
        if name not in self.files:
            raise ValueError(f"skill {self.name!r} has no script {name!r} to run as preflight")
        return self.files[name], args.strip()


@dataclass
class ScriptRun:
    """Where and how scripts run."""

    cwd: str = ""
    env: dict[str, str] = field(default_factory=dict)
    timeout: int = 30
    preflight_timeout: int = 600


def _frontmatter(text: str, where: Path) -> tuple[dict[str, str], str]:
    m = re.match(r"---\r?\n(.*?)\r?\n---\r?\n?(.*)", text, re.DOTALL)
    if not m:
        raise ValueError(f"{where}: SKILL.md needs a --- frontmatter block")
    meta = {k.strip(): v.strip() for k, _, v in (line.partition(":") for line in m.group(1).splitlines() if ":" in line)}
    return meta, m.group(2).strip()


def load_skills(dirs: list[str]) -> dict[str, Skill]:
    skills: dict[str, Skill] = {}
    for d in dirs:
        base = Path(d).expanduser()
        if not base.is_dir():
            raise ValueError(f"skills directory {d!r} does not exist")
        for sub in sorted(p for p in base.iterdir() if (p / "SKILL.md").is_file()):
            meta, body = _frontmatter((sub / "SKILL.md").read_text(encoding="utf-8"), sub / "SKILL.md")
            name, desc = meta.get("name", ""), meta.get("description", "")
            if name != sub.name or not NAME_RE.fullmatch(name):
                raise ValueError(f"{sub / 'SKILL.md'}: name must equal the directory name and match [a-z0-9-]{{1,64}}")
            if not 1 <= len(desc) <= 1024:
                raise ValueError(f"{sub / 'SKILL.md'}: description must be 1-1024 characters")
            skill = Skill(name, desc, body, sub.resolve())
            for f in sorted((sub / "scripts").glob("*")) if (sub / "scripts").is_dir() else []:
                if not f.is_file():
                    continue
                skill.files[f.name] = skill.files[f.stem] = f.resolve()
                if os.access(f, os.X_OK):
                    tool = f"run_{name}_{f.stem}"
                    if not TOOL_RE.fullmatch(tool):
                        raise ValueError(f"{f}: tool name {tool!r} must match [a-zA-Z0-9_-]{{1,64}}")
                    skill.scripts[tool] = f.resolve()
            skills[name] = skill  # a later directory overrides an earlier one
    return skills


def run_script(path: Path, args: str, run: ScriptRun, *, timeout: int, via_sh: bool = False) -> str:
    """stdout, then stderr after a marker, `[exit status: N]` on failure, capped; the process group is killed at the deadline."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("RRM_")}  # keep the server's own secrets out of scripts
    env.update(run.env)
    try:
        proc = subprocess.Popen(["sh", str(path)] if via_sh else [str(path)], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, cwd=run.cwd or None, env=env, start_new_session=True)
    except OSError as exc:
        return f"[could not run {path.name}: {exc}]"
    try:
        out, err = proc.communicate(args.encode(), timeout=timeout)
    except subprocess.TimeoutExpired:
        os.killpg(proc.pid, signal.SIGKILL)
        proc.communicate()
        return f"[timed out after {timeout}s]"
    text = out.decode("utf-8", "replace")
    if err.strip():
        text += "\n[stderr]\n" + err.decode("utf-8", "replace")
    if proc.returncode:
        text += f"\n[exit status: {proc.returncode}]"
    return text if len(text) <= OUTPUT_CAP else text[:OUTPUT_CAP] + "\n[output truncated]"
