"""The live backend's commands and borrowed contracts, with every OS seam scripted.

These run on every host: the backend is built without its Linux constructor gate
and ``_run``, ``/proc`` and the gateway modules are answered by the test. The
parts that need the real kernel filesystems live in test_bounded_restart_linux.py.
"""
from __future__ import annotations

import dataclasses
import http.client
import json
import sqlite3
import subprocess
import sys
import urllib.error
import urllib.request
from datetime import UTC, datetime, timedelta

import pytest

SHOW_OLD = (
    "MainPID=101\nInvocationID=old-invocation\nActiveState=active\nSubState=running\n"
    "ControlGroup=/user.slice/hermes.service\nRestart=always\nKillMode=control-group\nNRestarts=7\n"
)


def script_git_and_systemctl(monkeypatch, backend, harness, *, show=SHOW_OLD, remote=None, status=""):
    """Answer the backend's ``git`` and ``systemctl --user show`` commands; record their order."""
    remote = f"{harness.target_sha}\trefs/heads/batumi/live\n" if remote is None else remote
    commands = []
    git = {
        ("rev-parse", "HEAD"): harness.target_sha + "\n",
        ("rev-parse", "HEAD^{tree}"): "b" * 40 + "\n",
        ("branch", "--show-current"): "batumi/live-deploy\n",
        ("status", "--porcelain=v1"): status,
    }

    def run(command, *, timeout=10, check=True):
        commands.append((list(command), timeout))
        if command[:2] == ["git", "-C"]:
            tail = tuple(command[3:])
            if tail in git:
                return harness.completed(stdout=git[tail])
            if tail == ("ls-remote", "myfork", "refs/heads/batumi/live"):
                return harness.completed(stdout=remote)
        if command[:3] == ["systemctl", "--user", "show"]:
            return harness.completed(stdout=show)
        pytest.fail(f"unexpected command: {command}")

    monkeypatch.setattr(backend, "_run", run)
    return commands


def test_systemctl_commands_stay_in_the_user_scope_of_the_sealed_unit(
    controller, controller_path, tmp_path, harness, monkeypatch
):
    backend = harness.bare_backend(controller)
    manifest = harness.load_manifest(controller, tmp_path, controller_path)
    old = harness.old_identity(controller)
    monkeypatch.setattr(backend, "service_identity", lambda _manifest: old)
    monkeypatch.setattr(backend, "wall_now", lambda: harness.now)
    commands = []
    monkeypatch.setattr(backend, "_run", lambda command, **options: commands.append((command, options)) or harness.completed())

    backend.graceful_restart(manifest)
    backend.start(manifest)
    backend.force_kill(manifest, old)

    assert commands == [
        (["systemctl", "--user", "restart", "hermes-gateway.service"], {"timeout": 30}),
        (["systemctl", "--user", "start", "hermes-gateway.service"], {"timeout": 30}),
        (
            ["systemctl", "--user", "kill", "--kill-whom=all", "--signal=SIGKILL", "hermes-gateway.service"],
            {"timeout": 30},
        ),
    ]


def test_force_kill_fences_identity_and_authorization_before_the_command(
    controller, controller_path, tmp_path, harness, monkeypatch
):
    backend = harness.bare_backend(controller)
    manifest = harness.load_manifest(controller, tmp_path, controller_path)
    old = harness.old_identity(controller)
    commands = []
    monkeypatch.setattr(backend, "_run", lambda command, **options: commands.append(command) or harness.completed())

    def fenced(service, now, message):
        monkeypatch.setattr(backend, "service_identity", lambda _manifest: service)
        monkeypatch.setattr(backend, "wall_now", lambda: now)
        with pytest.raises(controller.ControllerBlocked, match=message):
            backend.force_kill(manifest, old)

    fenced(dataclasses.replace(old, proc_start_ticks="9999"), harness.now, "generation changed")
    fenced(old, manifest.expires_at, "authorization expired")
    assert commands == []


def test_only_a_failed_kill_command_is_reconcilable(
    controller, controller_path, tmp_path, harness, monkeypatch
):
    backend = harness.bare_backend(controller)
    manifest = harness.load_manifest(controller, tmp_path, controller_path)
    old = harness.old_identity(controller)
    monkeypatch.setattr(backend, "service_identity", lambda _manifest: old)
    monkeypatch.setattr(backend, "wall_now", lambda: harness.now)
    seen = []

    def failed_command(command, *, timeout, check=True):
        seen.append((command, timeout, check))
        raise controller.ControllerBlocked("command failed (1): systemctl kill: Invalid argument")

    monkeypatch.setattr(backend, "_run", failed_command)
    with pytest.raises(controller.ForceKillCommandFailed, match="Invalid argument") as failed:
        backend.force_kill(manifest, old)
    assert isinstance(failed.value, controller.ControllerBlocked)
    assert isinstance(failed.value.__cause__, controller.ControllerBlocked)
    assert not isinstance(failed.value.__cause__, controller.ForceKillCommandFailed)
    assert seen == [
        (["systemctl", "--user", "kill", "--kill-whom=all", "--signal=SIGKILL", "hermes-gateway.service"], 30, True)
    ]


def test_run_reports_the_failed_command_with_its_stderr(controller, harness, monkeypatch):
    backend = harness.bare_backend(controller)
    answers = {"git": harness.completed(128, stderr="fatal: not a git repository\n"), "true": harness.completed()}
    monkeypatch.setattr(subprocess, "run", lambda command, **options: answers[command[0]])

    with pytest.raises(controller.ControllerBlocked, match="command failed \\(128\\): git status: fatal: not a git repository") as blocked:
        backend._run(["git", "status"], timeout=30)
    assert not isinstance(blocked.value, controller.ForceKillCommandFailed)
    assert backend._run(["true"], check=False).returncode == 0


def test_service_identity_parses_show_output_and_binds_proc_start_ticks(
    controller, controller_path, tmp_path, harness, monkeypatch
):
    backend = harness.bare_backend(controller)
    manifest = harness.load_manifest(controller, tmp_path, controller_path)
    commands = script_git_and_systemctl(monkeypatch, backend, harness)
    monkeypatch.setattr(controller, "process_start_time_stdlib", lambda pid: 1001 if pid == 101 else None)

    identity = backend.service_identity(manifest)

    assert identity == harness.old_identity(controller)
    assert commands == [
        (
            [
                "systemctl", "--user", "show", "hermes-gateway.service",
                *[f"--property={name}" for name in (
                    "MainPID", "InvocationID", "ActiveState", "SubState",
                    "ControlGroup", "Restart", "KillMode", "NRestarts",
                )],
                "--no-pager",
            ],
            10,
        )
    ]


def test_service_identity_degrades_malformed_numbers_to_unknown(
    controller, controller_path, tmp_path, harness, monkeypatch
):
    backend = harness.bare_backend(controller)
    manifest = harness.load_manifest(controller, tmp_path, controller_path)
    script_git_and_systemctl(
        monkeypatch, backend, harness, show="MainPID=garbage\nNRestarts=x\nActiveState=active\n"
    )
    probed = []
    monkeypatch.setattr(controller, "process_start_time_stdlib", lambda pid: probed.append(pid))
    identity = backend.service_identity(manifest)
    assert (identity.pid, identity.n_restarts, identity.proc_start_ticks, identity.active_state) == (0, -1, "", "active")
    assert probed == []


def test_source_identity_reads_the_reviewed_fields_in_a_fixed_command_order(
    controller, controller_path, tmp_path, harness, monkeypatch
):
    backend = harness.bare_backend(controller)
    manifest = harness.load_manifest(controller, tmp_path, controller_path)
    commands = script_git_and_systemctl(monkeypatch, backend, harness)

    identity = backend.source_identity(manifest)

    assert identity == controller.SourceIdentity(
        head=harness.target_sha, tree="b" * 40, branch="batumi/live-deploy",
        remote_head=harness.target_sha, clean=True,
    )
    repo = str(manifest.repo)
    assert commands == [
        (["git", "-C", repo, "ls-remote", "myfork", "refs/heads/batumi/live"], 30),
        (["git", "-C", repo, "rev-parse", "HEAD"], 30),
        (["git", "-C", repo, "rev-parse", "HEAD^{tree}"], 30),
        (["git", "-C", repo, "branch", "--show-current"], 30),
        (["git", "-C", repo, "status", "--porcelain=v1"], 30),
    ]


def test_source_identity_reports_a_dirty_tree_and_other_refs_do_not_count(
    controller, controller_path, tmp_path, harness, monkeypatch
):
    backend = harness.bare_backend(controller)
    manifest = harness.load_manifest(controller, tmp_path, controller_path)
    script_git_and_systemctl(
        monkeypatch, backend, harness,
        remote=f"{harness.target_sha}\trefs/heads/batumi/deploy\n{harness.target_sha}\trefs/heads/batumi/live\n",
        status=" M hermes_cli/bounded_restart.py\n",
    )
    identity = backend.source_identity(manifest)
    assert identity.clean is False and identity.remote_head == harness.target_sha


@pytest.mark.parametrize(
    "remote",
    ["", f"{'a' * 40}\trefs/heads/batumi/deploy\n", f"{'a' * 40}\trefs/heads/batumi/live\n{'b' * 40}\trefs/heads/batumi/live\n"],
    ids=["absent", "other-ref", "ambiguous"],
)
def test_source_identity_blocks_when_the_remote_ref_is_not_exactly_one_object(
    controller, controller_path, tmp_path, harness, monkeypatch, remote
):
    backend = harness.bare_backend(controller)
    manifest = harness.load_manifest(controller, tmp_path, controller_path)
    script_git_and_systemctl(monkeypatch, backend, harness, remote=remote)
    with pytest.raises(controller.ControllerBlocked, match="exactly one object"):
        backend.source_identity(manifest)


def test_lifecycle_lease_binds_the_candidate_provenance(
    controller, controller_path, tmp_path, harness, monkeypatch, gateway_contracts
):
    backend = harness.bare_backend(controller)
    manifest = harness.load_manifest(controller, tmp_path, controller_path)
    monkeypatch.setattr(backend, "wall_now", lambda: harness.now)

    assert backend.acquire_lifecycle(manifest) is gateway_contracts.lease
    assert gateway_contracts.calls["lifecycle"] == {
        "home": manifest.hermes_home,
        "owner_token": manifest.transaction_id,
        "purpose": "bounded-restart",
        "provenance": {
            "source_head": manifest.expected_source.head,
            "source_tree": manifest.expected_source.tree,
            "artifact_sha256": manifest.manifest_sha256,
            "evidence_id": manifest.transaction_id,
        },
        "expires_at": manifest.expires_at,
        "now": harness.now,
    }


def test_lifecycle_lease_busy_is_blocked_with_its_cause(
    controller, controller_path, tmp_path, harness, monkeypatch, gateway_contracts
):
    backend = harness.bare_backend(controller)
    manifest = harness.load_manifest(controller, tmp_path, controller_path)
    monkeypatch.setattr(backend, "wall_now", lambda: harness.now)

    def busy(**_kwargs):
        raise gateway_contracts.blocked("lifecycle lease is busy: held by txn-20260831-z")

    monkeypatch.setattr(gateway_contracts.modules[0], "acquire_lifecycle_lease", busy)
    with pytest.raises(controller.ControllerBlocked, match="lifecycle lease is busy") as blocked:
        backend.acquire_lifecycle(manifest)
    assert isinstance(blocked.value.__cause__, gateway_contracts.blocked)


def test_missing_gateway_contracts_fail_closed_before_any_mutation(
    controller, controller_path, tmp_path, harness, monkeypatch
):
    backend = harness.bare_backend(controller)
    manifest = harness.load_manifest(controller, tmp_path, controller_path)
    monkeypatch.setitem(sys.modules, "gateway", None)
    monkeypatch.setitem(sys.modules, "gateway.lifecycle_lease", None)

    with pytest.raises(ModuleNotFoundError):
        controller.BoundedRestartController(manifest, backend).run(execute=True)
    assert not manifest.evidence_root.exists()


def test_drain_ownership_and_control_queries_carry_the_sealed_transaction(
    controller, controller_path, tmp_path, harness, monkeypatch, gateway_contracts
):
    backend = harness.bare_backend(controller)
    manifest = harness.load_manifest(controller, tmp_path, controller_path)

    assert backend.acquire_drain(manifest) == "drain"
    assert gateway_contracts.calls["drain"] == {
        "principal": "bounded-handoff-force-restart",
        "home": manifest.hermes_home,
        "suppress_notification": False,
        "owner_token": manifest.transaction_id,
    }
    assert backend._query_gateway(manifest, "status") is None
    assert gateway_contracts.calls["queries"] == [(manifest.hermes_home, "status", 2)]


class Response:
    def __init__(self, status, body):
        self.status = status
        self.body = body

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return False

    def read(self, _limit):
        return self.body


@pytest.mark.parametrize(
    "answer, healthy",
    [
        ((200, b'{"status": "ok"}'), True),
        ((200, b'{"status": "degraded"}'), False),
        ((503, b'{"status": "ok"}'), False),
        ((200, b"not json"), False),
        ((200, b"[]"), False),
        (urllib.error.URLError("refused"), False),
        (http.client.RemoteDisconnected(), False),
        (ConnectionResetError("reset"), False),
    ],
    ids=["ok", "degraded", "503", "not-json", "array", "url-error", "remote-disconnected", "reset"],
)
def test_health_check_requires_a_200_ok_json_object(
    controller, controller_path, tmp_path, harness, monkeypatch, answer, healthy
):
    backend = harness.bare_backend(controller)
    manifest = harness.load_manifest(controller, tmp_path, controller_path)
    probes = []

    def urlopen(url, timeout):
        probes.append((url, timeout))
        if isinstance(answer, Exception):
            raise answer
        return Response(*answer)

    monkeypatch.setattr(urllib.request, "urlopen", urlopen)
    assert backend.health_check(manifest, harness.replacement_identity(controller)) is healthy
    assert probes == [(manifest.health_url, 5)]


def test_cgroup_proof_reads_the_replacement_generation_not_the_old_one(
    controller, controller_path, tmp_path, harness, monkeypatch
):
    backend = harness.bare_backend(controller)
    manifest = harness.load_manifest(controller, tmp_path, controller_path)
    replacement = harness.replacement_identity(controller)
    monkeypatch.setattr(backend, "service_identity", lambda _manifest: dataclasses.replace(replacement, control_group="/user.slice/hermes.service.new"))
    read = []
    monkeypatch.setattr(backend, "_cgroup_pids", lambda group: read.append(group) or (202, 303))

    assert backend.old_cgroup_members_gone(manifest, (101, 111)) is True
    assert backend.old_cgroup_members_gone(manifest, (111, 303)) is False
    assert read == ["/user.slice/hermes.service.new"] * 2


def test_missing_cgroup_membership_blocks_instead_of_becoming_empty(
    controller, controller_path, tmp_path, harness, monkeypatch
):
    backend = harness.bare_backend(controller)
    manifest = harness.load_manifest(controller, tmp_path, controller_path)
    missing = tmp_path / "missing" / "cgroup.procs"
    monkeypatch.setattr(backend, "_cgroup_procs_path", lambda _group: missing)
    with pytest.raises(controller.ControllerBlocked, match="cannot read service cgroup membership"):
        backend._cgroup_pids(manifest.old_control_group)


def test_interruption_receipt_precedes_the_forced_kill(
    controller, controller_path, tmp_path, harness, monkeypatch
):
    backend = harness.bare_backend(controller)
    manifest = harness.load_manifest(controller, tmp_path, controller_path)
    monkeypatch.setattr(backend, "wall_now", lambda: harness.now)
    occupancy = controller.Occupancy(active_agents=2, cgroup_pids=(101, 111))

    backend.prepare_interruption(manifest, occupancy)

    assert json.loads((manifest.evidence_root / "interruption-intent.json").read_text(encoding="utf-8")) == {
        "schema": "hermes-bounded-handoff-interruption/v1",
        "transaction_id": manifest.transaction_id,
        "prepared_at": harness.now.isoformat(),
        "occupancy": occupancy.to_mapping(),
        "handoff_signal": "UNSUPPORTED",
    }


def test_unreadable_cron_database_blocks_occupancy(controller, tmp_path):
    home = tmp_path / "home"
    (home / "cron").mkdir(parents=True)
    database = sqlite3.connect(home / "cron" / "executions.db")
    try:
        with database:
            database.execute("CREATE TABLE other(status TEXT)")
    finally:
        database.close()
    with pytest.raises(controller.ControllerBlocked, match="cannot read cron running executions"):
        controller.SystemdOperations._count_running_cron(home)


def test_cli_preflight_runs_the_real_backend_and_writes_no_evidence(
    controller, controller_path, tmp_path, harness, monkeypatch, capsys
):
    raw = harness.manifest_mapping(tmp_path, controller_path)
    raw["authorization"]["expires_at"] = (datetime.now(UTC) + timedelta(hours=1)).isoformat()
    path = tmp_path / "manifest.json"
    path.write_text(json.dumps(raw), encoding="utf-8")
    backend = harness.bare_backend(controller)
    commands = script_git_and_systemctl(monkeypatch, backend, harness)
    monkeypatch.setattr(controller, "process_start_time_stdlib", lambda pid: 1001 if pid == 101 else None)
    monkeypatch.setattr(controller, "SystemdOperations", lambda: backend)
    manifest = controller._load_manifest(path, now=harness.now)

    assert controller.main(["--manifest", str(path)]) == 0

    result = json.loads(capsys.readouterr().out)
    assert result["state"] == "PREFLIGHT_PASS"
    assert result["source_identity"] == "PASS"
    assert result["old_service"]["proc_start_ticks"] == "1001"
    assert [command[0][:3] for command in commands] == [
        ["git", "-C", str(manifest.repo)],
        ["git", "-C", str(manifest.repo)],
        ["git", "-C", str(manifest.repo)],
        ["git", "-C", str(manifest.repo)],
        ["git", "-C", str(manifest.repo)],
        ["systemctl", "--user", "show"],
    ]
    assert not manifest.evidence_root.exists()


def test_cli_execute_blocks_on_service_identity_drift_before_any_restart(
    controller, controller_path, tmp_path, harness, monkeypatch, capsys, gateway_contracts
):
    raw = harness.manifest_mapping(tmp_path, controller_path)
    raw["authorization"]["expires_at"] = (datetime.now(UTC) + timedelta(hours=1)).isoformat()
    raw["service"]["old_proc_start_ticks"] = "1002"
    path = tmp_path / "manifest.json"
    path.write_text(json.dumps(raw), encoding="utf-8")
    backend = harness.bare_backend(controller)
    commands = script_git_and_systemctl(monkeypatch, backend, harness)
    monkeypatch.setattr(controller, "process_start_time_stdlib", lambda pid: 1001 if pid == 101 else None)
    monkeypatch.setattr(controller, "SystemdOperations", lambda: backend)

    assert controller.main(["--manifest", str(path), "--execute"]) == 2

    assert capsys.readouterr().err == "BLOCKED: service identity drift\n"
    assert gateway_contracts.lease.released is True
    assert [command[0][:2] for command in commands] == [["git", "-C"]] * 5 + [["systemctl", "--user"]]
    assert not (tmp_path / "evidence").exists()
