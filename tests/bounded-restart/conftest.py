"""Bounded restart controller contracts, run against a disposable profile.

The sealed ops copy is loaded by path, exactly as an operator runs it. No test
may reach systemd, git, the gateway control socket or the network: those seams
are closed for every test, so a regression that escapes the scripted operations
double fails loudly instead of touching a real gateway.

``harness`` hands the test modules the same scripted transactions, so the ops copy
can be checked on its own and against the Hermes source it came from.

Two seams open on purpose, each in its own tests. The installer's interpreter
probe runs for real against this test interpreter standing in for the gateway's
(``real_subprocess``); the native Linux lane reads this process's own ``/proc`` and
cgroup entries and is skipped elsewhere by the ``platforms`` marker.
"""
from __future__ import annotations

import ast
import hashlib
import importlib.util
import json
import shutil
import subprocess
import sys
import types
import urllib.request
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

REAL_SUBPROCESS_RUN = subprocess.run
REAL_SUBPROCESS_POPEN = subprocess.Popen

REPO = Path(__file__).resolve().parents[2]
CONTROLLER_DIR = REPO / "scripts" / "bounded-restart"
CONTROLLER = CONTROLLER_DIR / "hermes_bounded_restart.py"
INSTALLER = CONTROLLER_DIR / "install_bounded_restart.py"
SOURCE_PIN = json.loads((CONTROLLER_DIR / "SOURCE.json").read_text(encoding="utf-8"))
NOW = datetime(2026, 9, 1, 12, 0, tzinfo=UTC)
TARGET_SHA = "a" * 40
LEGACY_SHA = "c" * 40
DRAIN_PRINCIPAL = "bounded-handoff-force-restart"
KILL_ERROR = "command failed (1): systemctl kill: Invalid argument"


@pytest.fixture(autouse=True)
def isolated_profile(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()

    def unreachable(*_args, **_kwargs):
        raise AssertionError("contract tests never reach systemd, git or the network")

    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("HERMES_HOME", str(home / ".hermes"))
    monkeypatch.setattr(subprocess, "run", unreachable)
    monkeypatch.setattr(subprocess, "Popen", unreachable)
    monkeypatch.setattr(urllib.request, "urlopen", unreachable)


# ── platforms marker: the host-OS gate of the Hermes test tree, kept identical ──
# A test whose subject is genuinely OS-specific declares the host it belongs to and
# runs there; elsewhere it is skipped, never run against a patched sys.platform.

_PLATFORM_ALIASES = {
    "linux": ("linux",),
    "macos": ("darwin", "macos"),
    "windows": ("win32", "windows"),
    "posix": ("linux", "darwin"),
    "any": (),
}


def _platforms_skip_reason(item) -> str | None:
    host = sys.platform.lower()
    for mark in item.iter_markers("platforms"):
        specs = [str(spec).strip().lower() for spec in mark.args if str(spec).strip()]
        unknown = [spec for spec in specs if spec.removeprefix("not ").strip() not in _PLATFORM_ALIASES]
        if unknown:
            raise pytest.UsageError(f"platforms(): unknown spec(s) {unknown}")
        matched = False
        for spec in specs:
            negate = spec.startswith("not ")
            wanted = _PLATFORM_ALIASES[spec[4:].strip() if negate else spec]
            if (not wanted or host in wanted) is not negate:
                matched = True
                break
        if not matched:
            return f"platforms({', '.join(specs)}); host is {sys.platform}"
    return None


def pytest_configure(config):
    config.addinivalue_line(
        "markers",
        "platforms(*specs): run only on hosts matching a spec — linux/macos/windows/posix/any, 'not X' negation",
    )


def pytest_collection_modifyitems(config, items):
    for item in items:
        reason = _platforms_skip_reason(item)
        if reason is not None:
            item.add_marker(pytest.mark.skip(reason=reason))


@pytest.fixture
def real_subprocess(monkeypatch):
    """Let one test spawn real children: the installer's probes of the gateway interpreter."""
    monkeypatch.setattr(subprocess, "run", REAL_SUBPROCESS_RUN)
    monkeypatch.setattr(subprocess, "Popen", REAL_SUBPROCESS_POPEN)


def completed(returncode=0, stdout="", stderr=""):
    return subprocess.CompletedProcess(args=[], returncode=returncode, stdout=stdout, stderr=stderr)


@pytest.fixture
def gateway_contracts(monkeypatch):
    """The three private gateway modules the live backend borrows, reduced to the calls it makes."""

    class LifecycleLeaseBlocked(RuntimeError):
        pass

    calls = {"lifecycle": None, "drain": None, "queries": []}
    handle = SimpleNamespace(released=False)

    def read_drain_request(*, home):
        marker = Path(home) / ".drain_request.json"
        return json.loads(marker.read_text(encoding="utf-8")) if marker.exists() else None

    lease_module = types.ModuleType("gateway.lifecycle_lease")
    lease_module.LifecycleLeaseBlocked = LifecycleLeaseBlocked

    def acquire_lifecycle_lease(**kwargs):
        calls["lifecycle"] = kwargs
        handle.released = False
        return handle

    def release():
        handle.released = True

    lease_module.acquire_lifecycle_lease = acquire_lifecycle_lease
    handle.release = release
    drain = types.ModuleType("gateway.drain_control")

    def acquire_drain_ownership(**kwargs):
        calls["drain"] = kwargs
        return "drain"

    drain.acquire_drain_ownership = acquire_drain_ownership
    drain.read_drain_request = read_drain_request
    control = types.ModuleType("gateway.control_socket")

    def query_gateway_control(home, verb, *, params=None, timeout=None):
        calls["queries"].append((home, verb, timeout))

    control.query_gateway_control = query_gateway_control
    for name, module in (
        ("gateway.lifecycle_lease", lease_module),
        ("gateway.drain_control", drain),
        ("gateway.control_socket", control),
    ):
        monkeypatch.setitem(sys.modules, name, module)
    return SimpleNamespace(calls=calls, modules=(lease_module, drain, control), blocked=LifecycleLeaseBlocked, lease=handle)


def bare_backend(module):
    """The live backend without its Linux constructor gate; every seam is scripted per test."""
    return module.SystemdOperations.__new__(module.SystemdOperations)


@pytest.fixture
def drain_marker_reader(monkeypatch):
    """The gateway's private marker reader, reduced to its on-disk contract."""

    def read_drain_request(*, home):
        marker = Path(home) / ".drain_request.json"
        return json.loads(marker.read_text(encoding="utf-8")) if marker.exists() else None

    reader = types.ModuleType("gateway.drain_control")
    reader.read_drain_request = read_drain_request
    monkeypatch.setitem(sys.modules, "gateway.drain_control", reader)


def load_controller(path: Path, name: str):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="session")
def controller():
    return load_controller(CONTROLLER, "hermes_bounded_restart")


@pytest.fixture
def controller_path():
    return CONTROLLER


@pytest.fixture(scope="session")
def installer():
    return load_controller(INSTALLER, "install_bounded_restart")


@pytest.fixture
def installer_path():
    return INSTALLER


@pytest.fixture
def package(tmp_path):
    """This package staged the way an operator hands it over from a reviewed checkout."""
    staged = tmp_path / "package"
    staged.mkdir()
    for name in ("hermes_bounded_restart.py", "SOURCE.json"):
        shutil.copyfile(CONTROLLER_DIR / name, staged / name)
    return staged


@pytest.fixture
def gateway_python(tmp_path):
    """A stand-in for the gateway unit's interpreter: this interpreter, with the borrowed
    contracts importable the way an installed gateway makes them."""
    contracts = tmp_path / "gateway-site" / "gateway"
    contracts.mkdir(parents=True)
    (contracts / "__init__.py").write_text("", encoding="utf-8")
    (contracts / "lifecycle_lease.py").write_text(
        "class LifecycleLeaseBlocked(RuntimeError):\n    pass\n\n\ndef acquire_lifecycle_lease(**kwargs):\n    return 'lease'\n",
        encoding="utf-8",
    )
    (contracts / "drain_control.py").write_text(
        "def acquire_drain_ownership(**kwargs):\n    return 'drain'\n\n\ndef read_drain_request(*, home):\n    return None\n",
        encoding="utf-8",
    )
    (contracts / "control_socket.py").write_text(
        "def query_gateway_control(home, verb, *, params=None, timeout=None):\n    return None\n",
        encoding="utf-8",
    )
    wrapper = tmp_path / "gateway-bin" / "python"
    wrapper.parent.mkdir()
    # From its own empty directory: python -c puts the working directory first on sys.path.
    wrapper.write_text(
        f'#!/bin/sh\ncd "$(dirname "$0")" && PYTHONPATH="{tmp_path / "gateway-site"}" exec "{sys.executable}" "$@"\n',
        encoding="utf-8",
    )
    wrapper.chmod(0o755)
    return SimpleNamespace(path=wrapper, contracts=contracts)


def old_identity(module):
    return module.ServiceIdentity(
        pid=101,
        invocation_id="old-invocation",
        proc_start_ticks="1001",
        active_state="active",
        sub_state="running",
        control_group="/user.slice/hermes.service",
        restart_policy="always",
        kill_mode="control-group",
        n_restarts=7,
    )


def replacement_identity(module, *, n_restarts=7):
    return module.ServiceIdentity(
        pid=202,
        invocation_id="new-invocation",
        proc_start_ticks="2002",
        active_state="active",
        sub_state="running",
        control_group="/user.slice/hermes.service",
        restart_policy="always",
        kill_mode="control-group",
        n_restarts=n_restarts,
    )


def fake_ops_type(module):
    """A scripted ``Operations`` double built from one controller module's own types."""

    class FakeLifecycleLease:
        def __init__(self, ops):
            self.ops = ops

        def release(self):
            self.ops.events.append("lifecycle:release")

    class FakeDrain:
        def __init__(self, ops, token):
            self.ops = ops
            self.token = token

        def write_request(self):
            self.ops.events.append("drain:write")
            return {"owner_token": self.token}

        def refresh_request(self):
            self.ops.events.append("drain:refresh")
            return {"owner_token": self.token}

        def clear_request(self):
            self.ops.events.append("drain:clear")
            return True

        def clear_request_if_owned_or_absent(self):
            self.ops.events.append("drain:clear-if-owned-or-absent")
            return True

        def release(self):
            self.ops.events.append("drain:release")

    class FakeOps:
        lease_type = FakeLifecycleLease

        def __init__(
            self,
            *,
            occupancy=None,
            replacements=None,
            old_cgroup_gone=True,
            runtime_acceptance=None,
            force_kill_error=None,
            health_results=None,
            current_service=None,
            source_at_commit=None,
        ):
            self.wall = NOW
            self.mono = 0.0
            self.events = []
            self.old = old_identity(module)
            self.current_service = current_service or self.old
            self.source = module.SourceIdentity(
                head=TARGET_SHA,
                tree="b" * 40,
                branch="batumi/live-deploy",
                remote_head=TARGET_SHA,
                clean=True,
            )
            self.source_at_commit = source_at_commit
            self.occupancy = list(occupancy or [module.Occupancy(active_agents=0)])
            self.replacements = list(replacements or [])
            self.last_occupancy = self.occupancy[-1]
            self.cgroup_gone = old_cgroup_gone
            self.force_kill_error = force_kill_error
            self.health_results = health_results
            self.acceptance = dict(
                runtime_acceptance
                or {
                    "platforms": "PASS",
                    "scheduler": "PASS",
                    "session_store": "PASS",
                    "resumability": "PASS",
                    "drain_marker": "PASS",
                }
            )

        def wall_now(self):
            return self.wall

        def monotonic(self):
            return self.mono

        def sleep(self, seconds):
            self.mono += seconds
            self.wall += timedelta(seconds=seconds)

        def source_identity(self, manifest):
            self.events.append("source")
            if self.source_at_commit is not None and "drain:write" in self.events:
                return replace(self.source, head=self.source_at_commit)
            return self.source

        def service_identity(self, manifest):
            self.events.append("service")
            if "restart:force-kill" in self.events and self.replacements:
                self.current_service = self.replacements.pop(0)
            return self.current_service

        def acquire_lifecycle(self, manifest):
            self.events.append("lifecycle:acquire")
            return FakeLifecycleLease(self)

        def acquire_drain(self, manifest):
            self.events.append("drain:acquire")
            return FakeDrain(self, manifest.transaction_id)

        def sample_occupancy(self, manifest):
            self.events.append("occupancy")
            if self.occupancy:
                self.last_occupancy = self.occupancy.pop(0)
            return self.last_occupancy

        def graceful_restart(self, manifest):
            self.events.append("restart:graceful")
            self.current_service = replacement_identity(module)

        def prepare_interruption(self, manifest, occupancy):
            self.events.append("interruption:prepare")

        def force_kill(self, manifest, old):
            if self.force_kill_error is not None and not isinstance(self.force_kill_error, module.ForceKillCommandFailed):
                raise self.force_kill_error
            self.events.append("restart:force-kill")
            self.current_service = replace(old, active_state="inactive", sub_state="dead")
            if self.force_kill_error is not None:
                raise self.force_kill_error

        def start(self, manifest):
            self.events.append("restart:start")
            self.current_service = replacement_identity(module)

        def health_check(self, manifest, service):
            self.events.append("health")
            if self.health_results is None:
                return service.pid == 202 and service.active_state == "active"
            if isinstance(self.health_results, list):
                return self.health_results.pop(0)
            return bool(self.health_results)

        def old_cgroup_members_gone(self, manifest, old_pids):
            self.events.append("cgroup:verify")
            return self.cgroup_gone

        def runtime_acceptance(self, manifest, service):
            self.events.append("acceptance")
            return dict(self.acceptance)

    return FakeOps


def manifest_mapping(tmp_path: Path, controller_path: Path) -> dict:
    digest = hashlib.sha256(controller_path.read_bytes()).hexdigest()
    return {
        "schema": "hermes-bounded-handoff-force-restart/v1",
        "transaction_id": "txn-20260901-a",
        "controller": {"version": 8, "sha256": digest},
        "service": {
            "unit": "hermes-gateway.service",
            "scope": "user",
            "old_pid": 101,
            "old_invocation_id": "old-invocation",
            "old_proc_start_ticks": "1001",
            "old_control_group": "/user.slice/hermes.service",
            "old_n_restarts": 7,
        },
        "source": {
            "repo": str(tmp_path / "repo"),
            "head": TARGET_SHA,
            "tree": "b" * 40,
            "branch": "batumi/live-deploy",
            "remote": "myfork",
            "remote_ref": "refs/heads/batumi/live",
            "remote_head": TARGET_SHA,
            "require_clean": True,
        },
        "policy": {
            "handoff_deadline_seconds": 180,
            "sample_interval_seconds": 60,
            "stable_zero_samples": 2,
            "restart_budget": 1,
            "force_after_deadline": True,
            "replacement_wait_seconds": 5,
        },
        "authorization": {
            "actor": "operator",
            "approved_at": NOW.isoformat(),
            "expires_at": (NOW + timedelta(hours=1)).isoformat(),
            "scope": ["drain", "graceful_restart", "force_restart"],
        },
        "hermes_home": str(tmp_path / "hermes-home"),
        "evidence_root": str(tmp_path / "evidence"),
        "health_url": "http://127.0.0.1:8642/health",
        "acceptance": {"expected_platforms": ["telegram", "api_server", "buzz"]},
    }


def load_manifest(module, tmp_path: Path, controller_path: Path, mutate=None):
    raw = manifest_mapping(tmp_path, controller_path)
    if mutate:
        mutate(raw)
    return module.Manifest.from_mapping(raw, controller_path=controller_path, now=NOW)


def bootstrap_manifest(raw):
    raw["bootstrap"] = {"mode": "legacy-force-only", "old_code_sha": LEGACY_SHA}
    raw["authorization"]["scope"].append("bootstrap_force_only")


def expiring_authorization(raw):
    raw["authorization"]["expires_at"] = (NOW + timedelta(seconds=30)).isoformat()


def busy(module):
    return module.Occupancy(active_agents=1, cron_runs=1, cgroup_pids=(101, 111, 112))


def quiet(module):
    return module.Occupancy(active_agents=0, cgroup_pids=(101,))


def forced_handoff(module, **settings):
    return {
        "occupancy": [busy(module)] * 4,
        "replacements": [replacement_identity(module, n_restarts=8)],
        **settings,
    }


def write_drain_marker(manifest, *, owner="txn-20260901-a"):
    manifest.hermes_home.mkdir(parents=True, exist_ok=True)
    payload = {"action": "drain", "principal": DRAIN_PRINCIPAL, "owner_token": owner}
    (manifest.hermes_home / ".drain_request.json").write_text(json.dumps(payload), encoding="utf-8")


def write_committed_evidence(module, tmp_path: Path, manifest):
    """The evidence a controller leaves when it dies right after spending the restart budget."""
    evidence = manifest.evidence_root / "controller-result.json"
    evidence.parent.mkdir(parents=True)
    payload = {
        "schema": module.RESULT_SCHEMA,
        "transaction_id": manifest.transaction_id,
        "manifest_sha256": manifest.manifest_sha256,
        "controller_sha256": manifest.controller_sha256,
        "state": "RESTART_COMMITTED",
        "restart_mode": "FORCED",
        "restart_budget_consumed": 1,
        "overall": "BLOCKED",
        "old_service": old_identity(module).to_mapping(),
        "old_cgroup_pids": [101, 111],
        "samples": [],
    }
    evidence.write_text(json.dumps(payload, sort_keys=True), encoding="utf-8")


CASES = {
    "dry_run_preflight": {"execute": False, "ops": lambda module: {}},
    "graceful_handoff": {
        "ops": lambda module: {
            "occupancy": [module.Occupancy(active_agents=1, cgroup_pids=(101, 111)), quiet(module), quiet(module)]
        }
    },
    "busy_at_deadline": {"ops": forced_handoff},
    "force_kill_error_reconciled": {
        "ops": lambda module: forced_handoff(
            module,
            force_kill_error=module.ForceKillCommandFailed(KILL_ERROR),
            health_results=[False, True],
        )
    },
    "force_kill_error_unverified": {
        "ops": lambda module: forced_handoff(
            module,
            force_kill_error=module.ForceKillCommandFailed(KILL_ERROR),
            health_results=False,
        )
    },
    "force_kill_identity_block": {
        "ops": lambda module: forced_handoff(
            module,
            force_kill_error=module.ControllerBlocked("service generation changed before force kill"),
        )
    },
    "explicit_start_when_policy_does_not_replace": {
        "ops": lambda module: {"occupancy": [busy(module)] * 4}
    },
    "detached_worker_at_deadline": {
        "ops": lambda module: forced_handoff(
            module,
            occupancy=[module.Occupancy(detached_workers=1, cgroup_pids=(101, 111))] * 4,
        )
    },
    "bootstrap_quiet_still_forced": {
        "mutate": bootstrap_manifest,
        "ops": lambda module: {
            "occupancy": [quiet(module)] * 4,
            "replacements": [replacement_identity(module, n_restarts=8)],
        },
    },
    "authorization_expires_during_handoff": {
        "mutate": expiring_authorization,
        "ops": lambda module: {"occupancy": [busy(module)] * 4},
    },
    "source_drift_at_commit": {
        "ops": lambda module: {"occupancy": [quiet(module)] * 4, "source_at_commit": LEGACY_SHA}
    },
    "old_cgroup_unproven": {
        "ops": lambda module: {
            "occupancy": [module.Occupancy(active_agents=1, cgroup_pids=(101, 111)), quiet(module), quiet(module)],
            "old_cgroup_gone": False,
        }
    },
    "recovery_after_crash": {
        "prepare": write_committed_evidence,
        "ops": lambda module: {"current_service": replacement_identity(module, n_restarts=8)},
    },
    "dry_run_refuses_committed": {
        "execute": False,
        "prepare": write_committed_evidence,
        "ops": lambda module: {},
    },
}


def expect(error, state, overall, mode, budget, *, force_kills=0, graceful=0, starts=0, drain_clear=0):
    return {
        "error": error,
        "state": state,
        "overall": overall,
        "mode": mode,
        "budget": budget,
        "force_kills": force_kills,
        "graceful": graceful,
        "starts": starts,
        "drain_clear": drain_clear,
    }


VERIFIED = ("VERIFIED", "PASS")
COMMITTED_BLOCKED = ("RESTART_COMMITTED", "BLOCKED")

EXPECTED = {
    "dry_run_preflight": expect(None, "PREFLIGHT_PASS", "BLOCKED", "NOT_RUN", 0),
    "graceful_handoff": expect(None, *VERIFIED, "GRACEFUL", 1, graceful=1, drain_clear=1),
    "busy_at_deadline": expect(None, *VERIFIED, "FORCED", 1, force_kills=1, drain_clear=1),
    "force_kill_error_reconciled": expect(None, *VERIFIED, "FORCED", 1, force_kills=1, drain_clear=1),
    "force_kill_error_unverified": expect(
        "verification did not pass", *COMMITTED_BLOCKED, "FORCED", 1, force_kills=1
    ),
    "force_kill_identity_block": expect(
        "generation changed before force kill", *COMMITTED_BLOCKED, "FORCED", 1
    ),
    "explicit_start_when_policy_does_not_replace": expect(
        None, *VERIFIED, "FORCED", 1, force_kills=1, starts=1, drain_clear=1
    ),
    "detached_worker_at_deadline": expect(None, *VERIFIED, "FORCED", 1, force_kills=1, drain_clear=1),
    "bootstrap_quiet_still_forced": expect(None, *VERIFIED, "FORCED", 1, force_kills=1, drain_clear=1),
    "authorization_expires_during_handoff": expect(
        "authorization expired before mutation", "HANDOFF", "BLOCKED", "NOT_RUN", 0, drain_clear=1
    ),
    "source_drift_at_commit": expect(
        "source identity drift", "HANDOFF", "BLOCKED", "NOT_RUN", 0, drain_clear=1
    ),
    "old_cgroup_unproven": expect(
        "old cgroup members are not proven gone", "HEALTH_PASS", "FAIL", "GRACEFUL", 1, graceful=1
    ),
    "recovery_after_crash": expect(None, *VERIFIED, "FORCED", 1),
    "dry_run_refuses_committed": expect(
        "committed transaction requires execute-mode recovery", *COMMITTED_BLOCKED, "FORCED", 1
    ),
}


def _case_details(outcome):
    result = outcome["result"]
    events = outcome["events"]
    has = events.__contains__
    observed = {
        "dry_run_preflight": lambda: (list(events), outcome["mono"]),
        "graceful_handoff": lambda: (
            result["handoff_within_180s"], result["shutdown_cleanliness"],
            result["activation_health"], outcome["mono"],
        ),
        "busy_at_deadline": lambda: (
            result["handoff_within_180s"], result["shutdown_cleanliness"],
            result["remaining_occupancy"]["active_agents"], result["old_cgroup_gone"],
            outcome["mono"],
        ),
        "force_kill_error_reconciled": lambda: (
            result["force_kill_reconciled"], result["restart_count"],
            events.count("health"), events.count("drain:clear"), outcome["mono"],
        ),
        "force_kill_error_unverified": lambda: (
            result["force_kill_reconciled"], result["activation_health"],
            has("drain:clear"), has("drain:release"), outcome["mono"],
        ),
        "force_kill_identity_block": lambda: (
            "force_kill_reconciled" in result, result["restart_budget_consumed"],
            events.count("drain:clear"),
        ),
        "explicit_start_when_policy_does_not_replace": lambda: (
            result["explicit_start_issued"], events.count("restart:start"), outcome["mono"],
        ),
        "detached_worker_at_deadline": lambda: (
            result["remaining_occupancy"]["detached_workers"], has("interruption:prepare"),
        ),
        "bootstrap_quiet_still_forced": lambda: (
            result["remaining_occupancy"]["force_only"], has("restart:graceful"), outcome["mono"],
        ),
        "authorization_expires_during_handoff": lambda: (
            result["restart_budget_consumed"], has("restart:force-kill"),
            has("interruption:prepare"),
        ),
        "source_drift_at_commit": lambda: (
            result["restart_budget_consumed"], has("restart:graceful"),
        ),
        "old_cgroup_unproven": lambda: (
            result["old_cgroup_gone"], result["activation_health"], outcome["mono"],
        ),
        "recovery_after_crash": lambda: (
            result["recovered_after_restart_commit"], has("drain:clear-if-owned-or-absent"),
            has("restart:force-kill"), outcome["mono"],
        ),
        "dry_run_refuses_committed": lambda: (list(events), outcome["mono"]),
    }
    return observed[outcome["case"]]()


DETAILS = {
    "dry_run_preflight": (["source", "service"], 0.0),
    "graceful_handoff": ("PASS", "CLEAN", "PASS", 120.0),
    "busy_at_deadline": ("TIMEOUT", "UNCLEAN", 1, "PASS", 180.0),
    "force_kill_error_reconciled": (True, "PASS", 2, 1, 181.0),
    "force_kill_error_unverified": (False, "FAIL", False, True, 185.0),
    "force_kill_identity_block": (False, 1, 0),
    "explicit_start_when_policy_does_not_replace": (True, 1, 185.0),
    "detached_worker_at_deadline": (1, True),
    # Quiet as reported (force_only False): the bootstrap manifest alone forbids the graceful path.
    "bootstrap_quiet_still_forced": (False, False, 180.0),
    "authorization_expires_during_handoff": (0, False, False),
    "source_drift_at_commit": (0, False),
    "old_cgroup_unproven": ("FAIL", "PASS", 125.0),
    "recovery_after_crash": (True, True, False, 0.0),
    "dry_run_refuses_committed": ([], 0.0),
}


def raised(action, exceptions=(Exception,)):
    try:
        action()
    except exceptions as exc:
        return f"{type(exc).__name__}: {exc}"
    return None


def run_case(module, tmp_path: Path, controller_path: Path, case: str) -> dict:
    """Run one scripted transaction the way an operator would and report what was observed."""
    spec = CASES[case]
    manifest = load_manifest(module, tmp_path, controller_path, mutate=spec.get("mutate"))
    if "prepare" in spec:
        spec["prepare"](module, tmp_path, manifest)
    ops = fake_ops_type(module)(**spec["ops"](module))
    execute = spec.get("execute", True)
    result = None
    try:
        result = module.BoundedRestartController(manifest, ops).run(execute=execute)
        error = None
    except (module.ControllerBlocked, module.ControllerFailed) as exc:
        error = f"{type(exc).__name__}: {exc}"
    evidence = manifest.evidence_root / "controller-result.json"
    persisted = json.loads(evidence.read_text(encoding="utf-8")) if evidence.exists() else None
    if error is None and execute:
        assert result == persisted
    for record in (result, persisted):
        if record is not None:
            record.update(controller_sha256="<sealed>", manifest_sha256="<sealed>")
    return {"case": case, "error": error, "returned": result, "persisted": persisted,
            "result": result if error is None else persisted, "events": ops.events,
            "mono": ops.mono, "executes": execute}


def assert_matches(outcome: dict, expected: dict) -> None:
    if expected["error"] is None:
        assert outcome["error"] is None, outcome["error"]
    else:
        assert outcome["error"] is not None and expected["error"] in outcome["error"], outcome["error"]
    result = outcome["result"]
    for key in ("state", "overall", "mode", "budget"):
        assert result["restart_mode" if key == "mode" else "restart_budget_consumed" if key == "budget" else key] == expected[key], key
    events = outcome["events"]
    for key, event in (
        ("force_kills", "restart:force-kill"),
        ("graceful", "restart:graceful"),
        ("starts", "restart:start"),
        ("drain_clear", "drain:clear"),
    ):
        assert events.count(event) == expected[key], key


def assert_lease_discipline(outcome: dict) -> None:
    events = outcome["events"]
    if not outcome["executes"]:
        assert "lifecycle:acquire" not in events
        return
    assert events[0] == "lifecycle:acquire"
    assert events[-1] == "lifecycle:release"
    if "drain:acquire" in events:
        assert events.index("lifecycle:acquire") < events.index("drain:acquire") < events.index("drain:release")
    if "drain:clear" in events:
        assert events.index("drain:clear") < events.index("drain:release")
    if "acceptance" in events:
        assert events.index("drain:release") < events.index("acceptance") < events.index("lifecycle:release")


def assert_same_outcome(left: dict, right: dict) -> None:
    assert left["error"] == right["error"]
    assert left["returned"] == right["returned"]
    assert left["persisted"] == right["persisted"]
    assert left["events"] == right["events"]
    assert left["mono"] == right["mono"]


def lease_observations(module, tmp_path: Path, controller_path: Path) -> dict:
    """Lifecycle-lease discipline: held first, released on every exit, primary failure preserved."""
    ops_type = fake_ops_type(module)
    observed = {}
    fenced = (module.ControllerBlocked, module.ControllerFailed)

    def transaction(name):
        manifest = load_manifest(module, tmp_path / name, controller_path)
        return manifest, ops_type()

    manifest, ops = transaction("blocked")
    ops.source = replace(ops.source, head=LEGACY_SHA)
    run = module.BoundedRestartController(manifest, ops).run
    observed["blocked"] = {
        "error": raised(lambda: run(execute=True), fenced),
        "events": ops.events,
    }

    class BrokenRelease(ops_type.lease_type):
        def release(self):
            raise RuntimeError("release-tampered")

    manifest, ops = transaction("broken-release")
    ops.source = replace(ops.source, head=LEGACY_SHA)
    ops.acquire_lifecycle = lambda _manifest, lease=ops: BrokenRelease(lease)
    try:
        module.BoundedRestartController(manifest, ops).run(execute=True)
    except module.ControllerBlocked as exc:
        observed["broken_release"] = {"error": str(exc), "cause": type(exc.__cause__).__name__}

    def fail_source(_manifest):
        raise ValueError("unexpected-probe")

    manifest, ops = transaction("unexpected")
    ops.source_identity = fail_source
    observed["unexpected"] = {
        "error": raised(lambda: module.BoundedRestartController(manifest, ops).run(execute=True)),
        "events": ops.events,
    }
    return observed


def live_backend(module, monkeypatch, *, status, identify, cron_runs=0, cgroup=(101,)):
    """The live backend with every systemd surface replaced by scripted answers."""
    backend = module.SystemdOperations.__new__(module.SystemdOperations)
    service = old_identity(module)
    answers = {"status": status, "identify": identify}
    monkeypatch.setattr(backend, "service_identity", lambda _manifest: service)
    monkeypatch.setattr(backend, "_query_gateway", lambda _manifest, verb: answers[verb])
    monkeypatch.setattr(backend, "_count_running_cron", lambda _home: cron_runs)
    monkeypatch.setattr(backend, "_cgroup_pids", lambda _cgroup: cgroup)
    return backend, service


def identify_answer(pid, *, code_sha=TARGET_SHA):
    return {"pid": pid, "code_sha": code_sha}


def attributed_status(pid, *, foreground=2, cron=1, api=3, detached=4, total=10):
    occupancy = {"foreground_agents": foreground, "cron_runs": cron}
    if api is not None:
        occupancy["api_runs"] = api
    if detached is not None:
        occupancy["detached_workers"] = detached
    occupancy["total"] = total
    return {"pid": pid, "active_agents": total, "occupancy": occupancy}


def legacy_status(pid, *, state="running", active_agents=5, answering_pid=None, code_sha=LEGACY_SHA):
    return {
        "pid": pid,
        "answering_pid": pid if answering_pid is None else answering_pid,
        "code_sha": code_sha,
        "gateway_state": state,
        "active_agents": active_agents,
    }


LIVE = dict(legacy=False, identify=lambda pid: identify_answer(pid), cron_runs=2, cgroup=(101, 111), marker=None)
LEGACY = dict(legacy=True, identify=lambda pid: identify_answer(pid, code_sha=LEGACY_SHA), cron_runs=3, cgroup=(101, 111))

OCCUPANCY_CASES = {
    "missing_status": dict(LIVE, status=lambda pid: None),
    "attributed_counts": dict(LIVE, status=lambda pid: attributed_status(pid)),
    "missing_attribution": dict(LIVE, status=lambda pid: attributed_status(pid, api=None, detached=None)),
    "negative_count": dict(LIVE, status=lambda pid: attributed_status(pid, foreground=-1, total=9)),
    "inconsistent_total": dict(LIVE, status=lambda pid: attributed_status(pid, total=9)),
    "status_from_another_generation": dict(LIVE, status=lambda pid: attributed_status(303)),
    "identify_from_another_generation": dict(
        LIVE, status=lambda pid: attributed_status(pid), identify=lambda pid: identify_answer(303)
    ),
    "wrong_code_identity": dict(
        LIVE, status=lambda pid: attributed_status(pid), identify=lambda pid: identify_answer(pid, code_sha=LEGACY_SHA)
    ),
    "legacy_running": dict(LEGACY, status=lambda pid: legacy_status(pid), marker=None),
    "legacy_draining_owned": dict(
        LEGACY, marker="owned", status=lambda pid: legacy_status(pid, state="draining")
    ),
    "legacy_draining_foreign": dict(
        LEGACY, marker="foreign", status=lambda pid: legacy_status(pid, state="draining")
    ),
    "legacy_draining_without_marker": dict(LEGACY, marker=None, status=lambda pid: legacy_status(pid, state="draining")),
    "legacy_unknown_state": dict(LEGACY, marker=None, status=lambda pid: legacy_status(pid, state="stopped")),
    "legacy_negative_total": dict(LEGACY, marker=None, status=lambda pid: legacy_status(pid, active_agents=-1)),
    "legacy_answering_other_generation": dict(
        LEGACY, marker=None, status=lambda pid: legacy_status(pid, answering_pid=303)
    ),
    "legacy_status_code_drift": dict(LEGACY, marker=None, status=lambda pid: legacy_status(pid, code_sha="d" * 40)),
    "legacy_identify_code_drift": dict(
        LEGACY, marker=None, status=lambda pid: legacy_status(pid), identify=lambda pid: identify_answer(pid, code_sha="d" * 40)
    ),
}

_LIVE_OCCUPANCY = (
    "Occupancy(active_agents=2, cron_runs=2, api_runs=3, detached_workers=4, "
    "cgroup_pids=(101, 111), force_only=False) quiet_for=False"
)
_LEGACY_OCCUPANCY = (
    "Occupancy(active_agents=5, cron_runs=3, api_runs=0, detached_workers=0, "
    "cgroup_pids=(101, 111), force_only=True) quiet_for=False"
)
_UNAVAILABLE = "ControllerBlocked: live gateway occupancy is unavailable"
_MALFORMED = "ControllerBlocked: live gateway occupancy is malformed"

OCCUPANCY_EXPECTED = {
    "missing_status": _UNAVAILABLE,
    "attributed_counts": _LIVE_OCCUPANCY,
    "missing_attribution": _MALFORMED,
    "negative_count": _MALFORMED,
    "inconsistent_total": "ControllerBlocked: live gateway occupancy total is inconsistent",
    "status_from_another_generation": "ControllerBlocked: live gateway occupancy belongs to another generation",
    "identify_from_another_generation": "ControllerBlocked: live gateway occupancy belongs to another generation",
    "wrong_code_identity": "ControllerBlocked: live gateway occupancy has the wrong code identity",
    "legacy_running": _LEGACY_OCCUPANCY,
    "legacy_draining_owned": _LEGACY_OCCUPANCY,
    "legacy_draining_foreign": "ControllerBlocked: legacy draining status lacks the owned drain marker",
    "legacy_draining_without_marker": "ControllerBlocked: legacy draining status lacks the owned drain marker",
    "legacy_unknown_state": "ControllerBlocked: legacy gateway status is malformed",
    "legacy_negative_total": "ControllerBlocked: legacy gateway status is malformed",
    "legacy_answering_other_generation": "ControllerBlocked: legacy gateway status belongs to another generation",
    "legacy_status_code_drift": "ControllerBlocked: legacy gateway old code identity drift",
    "legacy_identify_code_drift": "ControllerBlocked: legacy gateway old code identity drift",
}


def occupancy_observation(module, monkeypatch, tmp_path: Path, controller_path: Path, case: str) -> str:
    spec = OCCUPANCY_CASES[case]
    mutate = bootstrap_manifest if spec["legacy"] else None
    manifest = load_manifest(module, tmp_path / case, controller_path, mutate=mutate)
    backend, service = live_backend(
        module,
        monkeypatch,
        status=spec["status"](101),
        identify=spec["identify"](101),
        cron_runs=spec["cron_runs"],
        cgroup=spec["cgroup"],
    )
    if spec["marker"]:
        owner = "foreign-transaction" if spec["marker"] == "foreign" else manifest.transaction_id
        write_drain_marker(manifest, owner=owner)
    try:
        observed = backend.sample_occupancy(manifest)
    except module.ControllerBlocked as exc:
        return f"ControllerBlocked: {exc}"
    return f"{observed!r} quiet_for={observed.quiet_for(service.pid)}"


def replacement_answers(
    *,
    pid=202,
    code_sha=TARGET_SHA,
    gateway_state="running",
    writer=202,
    scheduler_writer=None,
    session_writer=None,
    platform_state="connected",
    needs_attention=False,
):
    scheduler_writer = writer if scheduler_writer is None else scheduler_writer
    session_writer = writer if session_writer is None else session_writer
    status = {
        "pid": pid,
        "gateway_state": gateway_state,
        "platforms": {
            name: {"state": platform_state, "writer_pid": writer, "needs_attention": needs_attention}
            for name in ("telegram", "api_server", "buzz")
        },
        "scheduler": {"status": "running", "writer_pid": scheduler_writer},
        "session_store": {"status": "ok", "writer_pid": session_writer},
    }
    return {"status": status, "identify": {"pid": pid, "code_sha": code_sha}}


EVERY_SURFACE_PASS = {
    "platforms": "PASS",
    "scheduler": "PASS",
    "session_store": "PASS",
    "resumability": "PASS",
    "drain_marker": "PASS",
}
EVERY_SURFACE_FAIL = {name: "FAIL" for name in EVERY_SURFACE_PASS}

ACCEPTANCE_CASES = {
    "every_surface_bound_to_replacement": (dict(), EVERY_SURFACE_PASS),
    "stale_scheduler_writer": (dict(scheduler_writer=101), {**EVERY_SURFACE_PASS, "scheduler": "FAIL"}),
    "platform_needs_attention": (dict(needs_attention=True), {**EVERY_SURFACE_PASS, "platforms": "FAIL"}),
    "platform_writer_from_old_generation": (
        dict(writer=101, scheduler_writer=202, session_writer=202),
        {**EVERY_SURFACE_PASS, "platforms": "FAIL"},
    ),
    "platform_disconnected": (dict(platform_state="disconnected"), {**EVERY_SURFACE_PASS, "platforms": "FAIL"}),
    "old_code_identity": (dict(code_sha=LEGACY_SHA), EVERY_SURFACE_FAIL),
    "stale_generation": (dict(pid=101), EVERY_SURFACE_FAIL),
    "gateway_still_draining": (dict(gateway_state="draining"), EVERY_SURFACE_FAIL),
    "drain_marker_left_behind": (dict(marker=True), {**EVERY_SURFACE_PASS, "drain_marker": "FAIL"}),
}

ACCEPTANCE_EXPECTED = {
    name: repr(expected) for name, (_settings, expected) in ACCEPTANCE_CASES.items()
}


def acceptance_observation(module, monkeypatch, tmp_path: Path, controller_path: Path, case: str) -> str:
    settings = ACCEPTANCE_CASES[case][0]
    manifest = load_manifest(module, tmp_path / case, controller_path)
    answers = replacement_answers(**{key: value for key, value in settings.items() if key != "marker"})
    backend, _service = live_backend(
        module, monkeypatch, status=answers["status"], identify=answers["identify"], cgroup=()
    )
    if settings.get("marker"):
        write_drain_marker(manifest)
    return repr(backend.runtime_acceptance(manifest, replacement_identity(module)))


def proc_stat(field_22="987654321"):
    fields = [str(1000 + index) for index in range(25)]
    fields[18] = field_22
    return b"202 (worker (nested) name) S " + b" ".join(field.encode() for field in fields)


PROC_MISSING = "/proc/303/stat"
PROC_FILES = {
    "/proc/202/stat": proc_stat(),
    "/proc/404/stat": b"202 (no closing paren",
    "/proc/505/stat": proc_stat("not-a-number"),
}
PROC_CASES = {
    "field_22_after_last_paren": (202, 987654321),
    "gone_process": (303, None),
    "truncated_stat": (404, None),
    "non_numeric_start_time": (505, None),
}
PROC_EXPECTED = {name: value for name, (_pid, value) in PROC_CASES.items()}


def proc_start_observation(module, monkeypatch, case: str):
    class ScriptedProc:
        def __init__(self, path):
            self.path = path

        def read_bytes(self):
            if self.path == PROC_MISSING:
                raise FileNotFoundError(self.path)
            return PROC_FILES[self.path]

    # The helper's globals live in its defining module: the source imports it from hermes_cli.
    owner = sys.modules[module.process_start_time_stdlib.__module__]
    monkeypatch.setattr(owner, "Path", ScriptedProc)
    return module.process_start_time_stdlib(PROC_CASES[case][0])


def top_level(path: Path) -> tuple[dict[str, str], list[str]]:
    """Named definitions and the remaining non-import statements, as AST dumps."""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    definitions = {}
    statements = []
    for index, node in enumerate(tree.body):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            definitions[node.name] = ast.dump(node)
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            continue
        elif index == 0 and isinstance(node, ast.Expr):
            # The module docstring is the one prose edit the extraction is allowed.
            continue
        else:
            statements.append(ast.dump(node))
    return definitions, statements


def import_roots(path: Path) -> set[str]:
    roots = set()
    for node in ast.parse(path.read_text(encoding="utf-8")).body:
        if isinstance(node, ast.Import):
            roots.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            roots.add(node.module.split(".")[0])
    return roots


def function_body(path: Path, name: str) -> str:
    for node in ast.parse(path.read_text(encoding="utf-8")).body:
        if isinstance(node, ast.FunctionDef) and node.name == name:
            body = node.body[1:] if ast.get_docstring(node) is not None else node.body
            return ast.dump(ast.Module(body=body, type_ignores=[]))
    raise AssertionError(f"{path.name} defines no function {name}")


def pytest_generate_tests(metafunc):
    for name, table in (
        ("case", CASES),
        ("occupancy_case", OCCUPANCY_CASES),
        ("acceptance_case", ACCEPTANCE_CASES),
        ("proc_case", PROC_CASES),
    ):
        if name in metafunc.fixturenames:
            metafunc.parametrize(name, tuple(table))


@pytest.fixture
def harness():
    return SimpleNamespace(
        source_pin=SOURCE_PIN,
        now=NOW,
        legacy_sha=LEGACY_SHA,
        target_sha=TARGET_SHA,
        load_controller=load_controller,
        bare_backend=bare_backend,
        old_identity=old_identity,
        completed=completed,
        installer_path=INSTALLER,
        load_manifest=load_manifest,
        fake_ops_type=fake_ops_type,
        live_backend=live_backend,
        replacement_identity=replacement_identity,
        write_committed_evidence=write_committed_evidence,
        forced_handoff=forced_handoff,
        quiet=quiet,
        manifest_mapping=manifest_mapping,
        run_case=run_case,
        case_details=_case_details,
        expected=EXPECTED,
        details=DETAILS,
        assert_matches=assert_matches,
        assert_lease_discipline=assert_lease_discipline,
        assert_same_outcome=assert_same_outcome,
        lease_observations=lease_observations,
        occupancy_observation=occupancy_observation,
        occupancy_expected=OCCUPANCY_EXPECTED,
        acceptance_observation=acceptance_observation,
        acceptance_expected=ACCEPTANCE_EXPECTED,
        proc_start_observation=proc_start_observation,
        proc_expected=PROC_EXPECTED,
        top_level=top_level,
        import_roots=import_roots,
        function_body=function_body,
    )
