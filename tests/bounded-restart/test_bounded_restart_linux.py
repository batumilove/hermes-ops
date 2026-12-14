"""Native Linux acceptance of the live backend's kernel-backed fences.

hermes-agent's Linux lane carries these contracts for ``hermes_cli/bounded_restart.py``;
this module carries them for the ops copy, so the day that patch queue drops its own file
and tests, exactly one implementation keeps its Linux proof. They read this process's real
``/proc`` and cgroup entries, so they run on Linux only (the ``platforms`` marker skips
them elsewhere, never a patched ``sys.platform``). Everything else about the backend is
scripted on every host in test_bounded_restart_backend.py.
"""
from __future__ import annotations

import os
from pathlib import Path

import pytest

pytestmark = pytest.mark.platforms("linux")


def kernel_start_ticks(pid: int) -> int:
    """Field 22 of ``/proc/<pid>/stat``, parsed independently of the controller."""
    fields = Path(f"/proc/{pid}/stat").read_bytes().rsplit(b")", 1)[1].split()
    return int(fields[19])


def test_live_backend_constructs_on_linux(controller):
    assert isinstance(controller.SystemdOperations(), controller.SystemdOperations)


def test_process_identity_is_the_kernel_start_time_of_a_live_pid(controller):
    ticks = controller.process_start_time_stdlib(os.getpid())
    assert ticks > 0
    assert ticks == kernel_start_ticks(os.getpid())
    assert controller.process_start_time_stdlib(2**31 - 1) is None


def test_service_identity_binds_the_systemd_main_pid_to_its_proc_start_ticks(
    controller, controller_path, tmp_path, harness, monkeypatch
):
    backend = controller.SystemdOperations()
    manifest = harness.load_manifest(controller, tmp_path, controller_path)
    show = (
        f"MainPID={os.getpid()}\nInvocationID=inv\nActiveState=active\nSubState=running\n"
        "ControlGroup=/user.slice/hermes.service\nRestart=always\nKillMode=mixed\nNRestarts=7\n"
    )
    monkeypatch.setattr(backend, "_run", lambda command, **options: harness.completed(stdout=show))

    identity = backend.service_identity(manifest)

    assert identity.pid == os.getpid()
    assert identity.proc_start_ticks == str(kernel_start_ticks(os.getpid()))
    assert (identity.n_restarts, identity.kill_mode, identity.control_group) == (7, "mixed", "/user.slice/hermes.service")


def test_own_cgroup_membership_is_read_from_the_cgroup_filesystem(controller):
    unified = [line[3:] for line in Path("/proc/self/cgroup").read_text().splitlines() if line.startswith("0::")]
    if not unified:
        pytest.skip("no cgroup v2 unified hierarchy on this host")
    procs = controller.SystemdOperations._cgroup_procs_path(unified[0])
    if not os.access(procs, os.R_OK):
        pytest.skip(f"{procs} is not readable on this host")

    pids = controller.SystemdOperations()._cgroup_pids(unified[0])

    assert list(pids) == sorted(pids) and all(isinstance(pid, int) for pid in pids)
    assert os.getpid() in pids


def test_missing_cgroup_membership_blocks_instead_of_becoming_empty(controller, tmp_path, monkeypatch):
    backend = controller.SystemdOperations()
    monkeypatch.setattr(backend, "_cgroup_procs_path", lambda _group: tmp_path / "missing-cgroup.procs")
    with pytest.raises(controller.ControllerBlocked, match="cannot read service cgroup membership"):
        backend._cgroup_pids("/user.slice/hermes.service")
