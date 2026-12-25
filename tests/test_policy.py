"""The policy table: what it accepts, and that the browser offers the same keys and choices."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import pytest

from rrm.web import policy
from rrm.web.policy import FIELDS, normalize_policy

STATIC = Path(policy.__file__).parent / "static"


def test_the_defaults_are_valid_and_unchanged_by_validation() -> None:
    assert normalize_policy(dict(policy.DEFAULT_POLICY)) == policy.DEFAULT_POLICY


@pytest.mark.parametrize("key, bad", [("assign_to", [1]), ("escalate_to", None), ("escalate_after_hours", "soon"), ("escalate_after_hours", -1),
                                      ("llm_prices", None), ("dry_run", 1), ("sla_hours", True), ("daily_llm_cost", -0.5)])
def test_a_bad_value_is_refused_and_the_message_names_its_key(key: str, bad: Any) -> None:
    with pytest.raises(ValueError, match=f"^policy.{key} must be "):
        normalize_policy({key: bad})


def test_a_model_name_may_hold_colons() -> None:
    p = normalize_policy({"lenses": ["tests"], "lens_models": ["tests:llama3:8b"], "llm_prices": ["llama3:8b:1  2"]})
    assert (p["lens_models"], p["llm_prices"]) == (["tests: llama3:8b"], ["llama3:8b: 1 2"])


def test_the_browser_offers_every_key_with_the_choices_the_server_accepts() -> None:
    source = "\n".join(f.read_text() for f in STATIC.rglob("*.js") if f.name != "i18n.js")
    shown = dict(re.findall(r"^\s+\['([a-z_.]+)', '([a-z]+(?::[a-z_,]+)?)', ", source, re.M))
    assert {k.split(".")[0] for k in shown} == set(FIELDS)
    for path, kind in shown.items():
        if kind.startswith("enum:"):
            key, _, part = path.partition(".")
            for value in kind[5:].split(","):
                normalize_policy({key: {part: value} if part else value})
