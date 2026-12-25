from __future__ import annotations

from pathlib import Path

import pytest

from helpers import FakeAdapter, Harness, MockForge
from rrm.web import worker as worker_mod


@pytest.fixture
def web(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    h = Harness(tmp_path)
    h.adapter = FakeAdapter()  # type: ignore[attr-defined]
    monkeypatch.setattr(worker_mod, "project_adapter", lambda project: h.adapter)  # type: ignore[attr-defined]
    h.login()
    yield h
    h.close()


@pytest.fixture
def mock():
    m = MockForge()
    yield m
    m.srv.shutdown()
