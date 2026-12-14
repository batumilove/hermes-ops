"""Parity between the sealed ops copy and the Hermes source it was extracted from.

The module skips as a whole when no hermes-agent checkout is reachable, so the
ops suite runs on its own; with the checkout present, drift in either file fails.
"""
from __future__ import annotations

import hashlib
import importlib
import importlib.util
import os
import sys
from pathlib import Path

import pytest

LINUX_ONLY = pytest.mark.platforms("linux")

OPS_REPO = Path(__file__).resolve().parents[2]


def locate_source() -> Path | None:
    """HERMES_AGENT_ROOT, a sibling checkout, or this repo vendored inside one."""
    marker = Path("hermes_cli") / "bounded_restart.py"
    configured = os.environ.get("HERMES_AGENT_ROOT")
    for candidate in (Path(configured) if configured else None, OPS_REPO.parent / "hermes-agent", OPS_REPO.parent):
        if candidate is not None and (candidate / marker).is_file():
            return candidate
    return None


@pytest.fixture(scope="module")
def source():
    root = locate_source()
    if root is None:
        pytest.skip("no hermes-agent checkout reachable; set HERMES_AGENT_ROOT")
    if str(root) not in sys.path:
        sys.path.insert(0, str(root))
    spec = importlib.util.spec_from_file_location(
        "hermes_cli_bounded_restart_source", root / "hermes_cli" / "bounded_restart.py"
    )
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def source_path(source):
    return Path(source.__file__).resolve()


def test_source_matches_the_provenance_pin(source_path, harness):
    digest = hashlib.sha256(source_path.read_bytes()).hexdigest()
    assert digest == harness.source_pin["source_sha256"], (
        "hermes_cli/bounded_restart.py drifted from SOURCE.json: re-extract and re-pin"
    )


def test_ops_copy_is_the_source_plus_one_local_helper(source_path, controller_path, harness):
    source_definitions, source_statements = harness.top_level(source_path)
    ops_definitions, ops_statements = harness.top_level(controller_path)

    assert set(ops_definitions) - set(source_definitions) == {"process_start_time_stdlib"}
    assert set(source_definitions) - set(ops_definitions) == set()
    assert {name: ops_definitions[name] for name in source_definitions} == source_definitions
    assert ops_statements == source_statements
    assert harness.import_roots(source_path) - harness.import_roots(controller_path) == {"hermes_cli"}


def test_local_helper_carries_the_private_helpers_body(source_path, controller_path, harness):
    compat = importlib.import_module("hermes_cli._subprocess_compat")

    assert harness.function_body(controller_path, "process_start_time_stdlib") == harness.function_body(
        Path(compat.__file__).resolve(), "process_start_time_stdlib"
    )


def test_scripted_transaction_matches_the_source(
    source, source_path, controller, controller_path, tmp_path, harness, case
):
    from_source = harness.run_case(source, tmp_path / "source", source_path, case)
    from_ops = harness.run_case(controller, tmp_path / "ops", controller_path, case)

    harness.assert_matches(from_source, harness.expected[case])
    harness.assert_same_outcome(from_source, from_ops)


@LINUX_ONLY
def test_lifecycle_lease_filesystem_seam_matches_the_source(
    source, source_path, controller, controller_path, tmp_path, harness, monkeypatch
):
    """The hermes-agent Linux lane's real lease seam, run for both implementations."""

    def observe(module, name, path):
        manifest = harness.load_manifest(module, tmp_path / name, path)
        backend = module.SystemdOperations()
        monkeypatch.setattr(backend, "wall_now", lambda: harness.now)
        first = backend.acquire_lifecycle(manifest)
        try:
            with pytest.raises(module.ControllerBlocked, match="lifecycle lease is busy"):
                backend.acquire_lifecycle(manifest)
        finally:
            first.release()
        backend.acquire_lifecycle(manifest).release()
        return sorted(item.name for item in manifest.hermes_home.iterdir())

    assert observe(source, "source", source_path) == observe(controller, "ops", controller_path)


def test_lifecycle_lease_discipline_matches_the_source(
    source, source_path, controller, controller_path, tmp_path, harness
):
    assert harness.lease_observations(source, tmp_path / "source", source_path) == (
        harness.lease_observations(controller, tmp_path / "ops", controller_path)
    )


def test_live_occupancy_matches_the_source(
    source, source_path, controller, controller_path, tmp_path, harness, drain_marker_reader, monkeypatch, occupancy_case
):
    from_source = harness.occupancy_observation(
        source, monkeypatch, tmp_path / "source", source_path, occupancy_case
    )
    from_ops = harness.occupancy_observation(
        controller, monkeypatch, tmp_path / "ops", controller_path, occupancy_case
    )
    assert from_source == from_ops == harness.occupancy_expected[occupancy_case]


def test_runtime_acceptance_matches_the_source(
    source, source_path, controller, controller_path, tmp_path, harness, drain_marker_reader, monkeypatch, acceptance_case
):
    from_source = harness.acceptance_observation(
        source, monkeypatch, tmp_path / "source", source_path, acceptance_case
    )
    from_ops = harness.acceptance_observation(
        controller, monkeypatch, tmp_path / "ops", controller_path, acceptance_case
    )
    assert from_source == from_ops == harness.acceptance_expected[acceptance_case]


def test_process_start_time_matches_the_private_helper(source, controller, harness, monkeypatch, proc_case):
    from_source = harness.proc_start_observation(source, monkeypatch, proc_case)
    from_ops = harness.proc_start_observation(controller, monkeypatch, proc_case)
    assert from_source == from_ops == harness.proc_expected[proc_case]
