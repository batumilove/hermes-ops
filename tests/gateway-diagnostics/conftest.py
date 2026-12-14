"""Gateway diagnostics contracts, run against a disposable profile home.

The reader is loaded by path, exactly as an operator runs it, and every home it reads is
built inside the test. No test may spawn a process or reach the network: the reader is
read-only, so a regression that escapes the filesystem fails loudly.

One seam opens on purpose. ``source`` is the sibling hermes-agent checkout; when it is
reachable the reader is checked against evidence written by the gateway's own writers, so
the on-disk contract (canonical digest, file name, sequence) is proven rather than mirrored.
"""
from __future__ import annotations

import importlib.util
import os
import subprocess
import sys
import urllib.request
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
TOOL = REPO / "scripts" / "gateway-diagnostics" / "gateway_diagnostics.py"


@pytest.fixture(autouse=True)
def isolated_profile(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()

    def unreachable(*_args, **_kwargs):
        raise AssertionError("the diagnostics reader never spawns processes or reaches the network")

    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("HERMES_HOME", raising=False)
    monkeypatch.setattr(subprocess, "run", unreachable)
    monkeypatch.setattr(subprocess, "Popen", unreachable)
    monkeypatch.setattr(urllib.request, "urlopen", unreachable)


def locate_source() -> Path | None:
    """HERMES_AGENT_ROOT, a sibling checkout, or this repo vendored inside one."""
    marker = Path("gateway") / "drain_attribution.py"
    configured = os.environ.get("HERMES_AGENT_ROOT")
    for candidate in (Path(configured) if configured else None, REPO.parent / "hermes-agent", REPO.parent):
        if candidate is not None and (candidate / marker).is_file():
            return candidate
    return None


@pytest.fixture(scope="module")
def tool():
    spec = importlib.util.spec_from_file_location("gateway_diagnostics", TOOL)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def source(tmp_path_factory):
    """The hermes-agent checkout whose writers produce the evidence the reader must parse."""
    root = locate_source()
    if root is None:
        pytest.skip("no hermes-agent checkout reachable; set HERMES_AGENT_ROOT")
    os.environ["HERMES_HOME"] = str(tmp_path_factory.mktemp("source-home"))
    if str(root) not in sys.path:
        sys.path.insert(0, str(root))
    return root
