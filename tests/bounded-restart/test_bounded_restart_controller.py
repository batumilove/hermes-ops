"""Contracts of the sealed ops copy that hold without a Hermes checkout."""
from __future__ import annotations

import dataclasses
import hashlib
import sys

import pytest


def test_sealed_copy_matches_its_source_pin(controller_path, harness):
    sealed = hashlib.sha256(controller_path.read_bytes()).hexdigest()
    assert sealed == harness.source_pin["extracted_sha256"]


def test_controller_hash_is_printed_without_a_manifest(controller, controller_path, capsys):
    assert controller.main(["--print-controller-sha256"]) == 0
    assert capsys.readouterr().out.strip() == hashlib.sha256(controller_path.read_bytes()).hexdigest()


def test_loading_the_controller_imports_no_hermes_module(controller_path, harness):
    def hermes_modules():
        return {name for name in sys.modules if name.split(".")[0] in {"hermes_cli", "gateway"}}

    before = hermes_modules()
    harness.load_controller(controller_path, "hermes_bounded_restart_probe")
    assert hermes_modules() == before


def test_controller_imports_only_the_standard_library(controller_path, harness):
    assert harness.import_roots(controller_path) - {"__future__"} <= sys.stdlib_module_names


def test_cli_blocks_without_a_sealed_manifest(controller, tmp_path, capsys):
    assert controller.main(["--manifest", str(tmp_path / "absent.json")]) == 2
    assert "BLOCKED: cannot read manifest" in capsys.readouterr().err


def test_scripted_transaction_outcome(controller, controller_path, tmp_path, harness, case):
    outcome = harness.run_case(controller, tmp_path, controller_path, case)

    harness.assert_matches(outcome, harness.expected[case])
    harness.assert_lease_discipline(outcome)
    assert harness.case_details(outcome) == harness.details[case]


def test_lifecycle_lease_is_held_first_and_released_on_every_exit(
    controller, controller_path, tmp_path, harness
):
    assert harness.lease_observations(controller, tmp_path, controller_path) == {
        "blocked": {
            "error": "ControllerBlocked: source identity drift",
            "events": ["lifecycle:acquire", "source", "lifecycle:release"],
        },
        "broken_release": {
            "error": "source identity drift; lifecycle lease release also failed: release-tampered",
            "cause": "ControllerBlocked",
        },
        "unexpected": {
            "error": "ValueError: unexpected-probe",
            "events": ["lifecycle:acquire", "lifecycle:release"],
        },
    }


def test_live_backend_refuses_non_linux_hosts(controller, monkeypatch):
    monkeypatch.setattr(controller.sys, "platform", "darwin")
    with pytest.raises(controller.ControllerBlocked, match="requires Linux"):
        controller.SystemdOperations()


def test_live_backend_refuses_anything_but_a_user_cgroup(
    controller, controller_path, tmp_path, harness
):
    backend = controller.SystemdOperations.__new__(controller.SystemdOperations)
    manifest = harness.load_manifest(controller, tmp_path, controller_path)

    with pytest.raises(controller.ControllerBlocked, match="only user systemd units"):
        backend._systemctl(dataclasses.replace(manifest, service_scope="system"))
    assert backend._systemctl(manifest) == ["systemctl", "--user"]

    for unsafe in ("/user.slice/../../escape", "user.slice/hermes.service"):
        with pytest.raises(controller.ControllerBlocked, match="unsafe systemd ControlGroup path"):
            backend._cgroup_procs_path(unsafe)
    cgroup = "/user.slice/hermes.service"
    assert str(backend._cgroup_procs_path(cgroup)) == f"/sys/fs/cgroup{cgroup}/cgroup.procs"


def test_live_occupancy_is_bound_to_the_queried_generation(
    controller, controller_path, tmp_path, harness, drain_marker_reader, monkeypatch, occupancy_case
):
    observed = harness.occupancy_observation(
        controller, monkeypatch, tmp_path, controller_path, occupancy_case
    )
    assert observed == harness.occupancy_expected[occupancy_case]


def test_runtime_acceptance_binds_every_surface_to_the_replacement(
    controller, controller_path, tmp_path, harness, drain_marker_reader, monkeypatch, acceptance_case
):
    observed = harness.acceptance_observation(
        controller, monkeypatch, tmp_path, controller_path, acceptance_case
    )
    assert observed == harness.acceptance_expected[acceptance_case]


def test_process_start_time_reads_proc_field_22(controller, harness, monkeypatch, proc_case):
    observed = harness.proc_start_observation(controller, monkeypatch, proc_case)
    assert observed == harness.proc_expected[proc_case]


@pytest.mark.parametrize(
    "mutate, message",
    [
        (lambda raw: raw["controller"].update(sha256="0" * 64), "does not match executable bytes"),
        (lambda raw: raw["controller"].update(version=9), "controller.version must be 8"),
        (lambda raw: raw["policy"].update(handoff_deadline_seconds=179), "exactly 180 seconds"),
        (lambda raw: raw["policy"].update(restart_budget=2), "restart_budget must be exactly 1"),
        (lambda raw: raw["policy"].update(force_after_deadline=False), "force_after_deadline must be true"),
        (lambda raw: raw["authorization"].update(scope=["drain"]), "missing force_restart, graceful_restart"),
        (lambda raw: raw["authorization"].update(expires_at="2026-09-01T12:00:00+00:00"), "authorization expired"),
        (lambda raw: raw.update(health_url="file:///health"), "health_url must use http or https"),
        (
            lambda raw: raw.update(bootstrap={"mode": "legacy-force-only", "old_code_sha": "c" * 40}),
            "missing bootstrap_force_only",
        ),
        (
            lambda raw: raw["authorization"]["scope"].append("bootstrap_force_only")
            or raw.update(bootstrap={"mode": "legacy-force-only", "old_code_sha": raw["source"]["head"]}),
            "must differ from target source",
        ),
    ],
)
def test_manifest_fences_fail_closed(controller, controller_path, tmp_path, harness, mutate, message):
    raw = harness.manifest_mapping(tmp_path, controller_path)
    mutate(raw)
    with pytest.raises(ValueError, match=message):
        controller.Manifest.from_mapping(raw, controller_path=controller_path, now=harness.now)
