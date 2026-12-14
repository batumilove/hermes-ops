"""Contracts of the gateway shutdown-evidence reader."""
from __future__ import annotations

import hashlib
import importlib
import importlib.util
import json
import os
import sys
import threading
from pathlib import Path

import pytest

TOOL = Path(__file__).resolve().parents[2] / "scripts" / "gateway-diagnostics" / "gateway_diagnostics.py"
NOW = 1_797_238_800.0  # 2026-12-14T09:00:00Z
GENERATION = {
    "pid": 4242,
    "process_start_ticks": "987654",
    "invocation_id": "invocation-abc",
    "instantiation_epoch": "boot-id:1111",
}
SECRET = "telegram:999:dm:secret-user"
AGENT_UNIT = {
    "unit_id": f"agent:{SECRET}", "category": "agent", "session_key": SECRET, "session_id": "session-SECRET",
    "phase": "active", "work_class": "user_turn", "drain_blocking": True,
}
CRON_UNIT = {
    "unit_id": "cron:job-SECRET:exec-1", "category": "cron", "job_id": "job-SECRET", "execution_id": "exec-1",
    "phase": "running", "work_class": "scheduled_job", "drain_blocking": True,
}


def _canonical(payload) -> bytes:
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")


def _record(*, sequence, phase, counts, units=(), complete=True, omissions=(),
            recorded_at="2026-12-14T09:00:00+00:00", generation=GENERATION, digest=None):
    payload = {
        "schema_version": 1, "recorded_at": recorded_at, "generation": generation, "sequence": sequence,
        "phase": phase, "counts": {**counts, "total": sum(counts.values())}, "units": list(units),
        "attribution_complete": complete and not omissions, "omissions": list(omissions),
    }
    payload["record_sha256"] = digest or hashlib.sha256(_canonical(payload)).hexdigest()
    return payload


def _write_life(home: Path, records, *, generation=GENERATION, name=None):
    digest = hashlib.sha256(_canonical(generation)).hexdigest()[:16]
    path = home / "state" / "gateway-drain-attribution" / (name or f"gateway-{generation['pid']}-{digest}.jsonl")
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        for record in records:
            handle.write(json.dumps(record, sort_keys=True, separators=(",", ":")) + "\n")
    return path


def _lifecycle(home: Path, **fields):
    path = home / "state" / "gateway.lifecycle.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(fields), encoding="utf-8")


def _clean_home(tmp_path: Path) -> Path:
    home = tmp_path / "profile"
    home.mkdir()
    _lifecycle(home, phase="exited", pid=GENERATION["pid"], exit_code=0, exit_reason="graceful_shutdown",
               started_at="2026-12-14T08:00:00+00:00", exited_at="2026-12-14T09:00:03+00:00")
    (home / ".clean_shutdown").touch()
    _write_life(home, [
        _record(sequence=1, phase="drain_start", counts={"agent": 1, "cron": 0, "api": 0}, units=[AGENT_UNIT],
                recorded_at="2026-12-14T09:00:00+00:00"),
        _record(sequence=2, phase="pre_timeout", counts={"agent": 1, "cron": 0, "api": 0}, units=[AGENT_UNIT],
                recorded_at="2026-12-14T09:00:01+00:00"),
        _record(sequence=3, phase="clean_exit", counts={"agent": 0, "cron": 0, "api": 0},
                recorded_at="2026-12-14T09:00:03+00:00"),
    ])
    return home


def _codes(report: dict, severity: str | None = None) -> set[str]:
    return {finding["code"] for finding in report["findings"] if severity is None or finding["severity"] == severity}


def _fresh_copy():
    spec = importlib.util.spec_from_file_location("gateway_diagnostics_probe", TOOL)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _tree(home: Path) -> dict:
    return {str(path.relative_to(home)): (path.stat().st_size, path.stat().st_mtime_ns)
            for path in home.rglob("*") if path.is_file()}


def test_reader_imports_no_hermes_module():
    def hermes_modules():
        return {name for name in sys.modules if name.split(".")[0] in {"hermes_cli", "gateway", "agent", "tools"}}

    before = hermes_modules()
    _fresh_copy()
    assert hermes_modules() == before


def test_clean_exit_is_verified_end_to_end_and_exits_zero(tool, tmp_path, capsys):
    home = _clean_home(tmp_path)
    before = _tree(home)

    assert tool.main(["--home", str(home)]) == 0

    assert _tree(home) == before, "the reader wrote into the profile"
    report = tool.collect(home)
    life = report["drain_attribution"]["lives"][0]
    assert life["records"] == 3
    assert life["digest_failures"] == 0 and life["sequence_gaps"] == [] and life["sequence_out_of_order"] is False
    assert life["name_matches_generation"] is True
    assert life["terminal_phase"] == "clean_exit"
    assert life["peak_work"] == {"agent": 1, "cron": 0, "api": 0, "total": 1}
    assert life["last_busy"]["by_work_class"] == {"user_turn": 1}
    assert _codes(report, "warn") == set()
    assert _codes(report) >= {"clean_exit", "attribution_retained"}
    text = capsys.readouterr().out
    assert "lifecycle: exited  exit_reason=graceful_shutdown" in text
    assert "terminal=clean_exit" in text
    assert SECRET not in text


def test_tampered_digest_gap_and_generation_drift_are_integrity_warnings(tool, tmp_path):
    home = tmp_path / "profile"
    home.mkdir()
    _write_life(home, [
        _record(sequence=1, phase="begin", counts={"agent": 1, "cron": 0, "api": 0}, units=[AGENT_UNIT]),
        _record(sequence=3, phase="clean_exit", counts={"agent": 0, "cron": 0, "api": 0}, digest="0" * 64),
    ])
    # A file whose name does not derive from its records' generation: content wins for identity.
    _write_life(home, [_record(sequence=1, phase="begin", counts={"agent": 0, "cron": 0, "api": 0})],
                name="gateway-1-deadbeefdeadbeef.jsonl")

    report = tool.collect(home, identifiers=True)

    lives = {life["file"]: life for life in report["drain_attribution"]["lives"]}
    tampered = next(life for name, life in lives.items() if name.startswith("gateway-4242-"))
    assert tampered["digest_failures"] == 1
    assert tampered["sequence_gaps"] == [2]
    misplaced = lives["gateway-1-deadbeefdeadbeef.jsonl"]
    assert misplaced["name_matches_generation"] is False
    assert misplaced["pid"] == GENERATION["pid"], "the pid comes from the content, never from the file name"
    assert _codes(report, "warn") == {
        "attribution_digest_mismatch", "attribution_sequence_gap", "attribution_generation_mismatch",
    }


def test_sparse_and_repeated_sequences_keep_the_diagnostic_bounded(tool, tmp_path):
    record = _record(sequence=10**10, phase="clean_exit", counts={})
    _write_life(tmp_path, [record, record])
    life = tool.collect(tmp_path)["drain_attribution"]["lives"][0]
    assert life["sequence_gap_count"] == 10**10 - 1
    assert life["sequence_gaps"] == list(range(1, 65))
    assert life["sequence_out_of_order"]


def test_out_of_order_sequences_are_reported(tool, tmp_path):
    home = tmp_path / "profile"
    home.mkdir()
    _write_life(home, [
        _record(sequence=2, phase="post_interrupt", counts={"agent": 0, "cron": 0, "api": 0}),
        _record(sequence=1, phase="begin", counts={"agent": 1, "cron": 0, "api": 0}),
    ])

    life = tool.collect(home)["drain_attribution"]["lives"][0]

    assert life["sequence_out_of_order"] is True and life["sequence_gaps"] == []
    assert "attribution_sequence_gap" in _codes(tool.collect(home), "warn")


def test_unreadable_and_unknown_schema_lines_are_not_silently_dropped(tool, tmp_path):
    home = tmp_path / "profile"
    home.mkdir()
    path = _write_life(home, [_record(sequence=1, phase="clean_exit", counts={"agent": 0, "cron": 0, "api": 0})])
    with path.open("a", encoding="utf-8") as handle:
        handle.write('{"schema_version": 9, "sequence": 2}\n')
        handle.write("{torn write\n")

    report = tool.collect(home)

    life = report["drain_attribution"]["lives"][0]
    assert life["records"] == 1 and life["unsupported_schema_lines"] == 1 and life["unreadable_lines"] == 1
    assert _codes(report, "warn") == {"attribution_unreadable", "attribution_schema_unsupported"}


def test_incomplete_records_name_their_omissions(tool, tmp_path):
    home = tmp_path / "profile"
    home.mkdir()
    _write_life(home, [
        _record(sequence=1, phase="begin", counts={"agent": 3, "cron": 0, "api": 0}, units=[AGENT_UNIT],
                complete=False, omissions=["units_truncated:2"]),
        _record(sequence=2, phase="cleanup_incomplete", counts={"agent": 0, "cron": 0, "api": 0},
                recorded_at="2026-12-14T09:00:02+00:00"),
    ])
    _lifecycle(home, phase="exited", pid=GENERATION["pid"], exit_reason="shutdown_watchdog")

    report = tool.collect(home)

    phases = report["drain_attribution"]["lives"][0]["phases"]
    assert phases[0]["attribution_complete"] is False and phases[0]["omissions"] == ["units_truncated:2"]
    assert _codes(report, "warn") >= {"attribution_incomplete", "cleanup_incomplete", "watchdog_exit"}


@pytest.mark.parametrize("phase,pid_alive,warns,expected", [
    ("running", True, False, {"attribution_open_live", "gateway_running"}),
    ("running", False, True, {"exit_without_terminal_attribution", "unclean_exit"}),
    ("exited", None, True, {"exit_without_terminal_attribution", "exited_without_clean_marker"}),
])
def test_open_drain_evidence_warns_only_when_nothing_is_running(tool, tmp_path, monkeypatch, phase, pid_alive, warns, expected):
    home = tmp_path / "profile"
    home.mkdir()
    _write_life(home, [_record(sequence=1, phase="drain_start", counts={"agent": 1, "cron": 0, "api": 0}, units=[AGENT_UNIT])])
    _lifecycle(home, phase=phase, pid=GENERATION["pid"], exit_reason="graceful_shutdown",
               exited_at="2026-12-14T09:00:03+00:00")
    monkeypatch.setattr(tool, "_pid_alive", lambda _pid: pid_alive)

    report = tool.collect(home)

    assert bool(_codes(report, "warn")) is warns
    assert _codes(report) >= expected


def test_the_life_the_sentinel_names_is_the_one_judged(tool, tmp_path):
    home = tmp_path / "profile"
    home.mkdir()
    older = dict(GENERATION, pid=4141, invocation_id="older")
    _write_life(home, [_record(sequence=1, phase="begin", counts={"agent": 0, "cron": 0, "api": 0},
                               recorded_at="2026-12-14T09:30:00+00:00", generation=older)], generation=older)
    _write_life(home, [_record(sequence=1, phase="begin", counts={"agent": 0, "cron": 0, "api": 0}),
                       _record(sequence=2, phase="clean_exit", counts={"agent": 0, "cron": 0, "api": 0},
                               recorded_at="2026-12-14T09:00:02+00:00")])
    _lifecycle(home, phase="exited", pid=GENERATION["pid"], exit_reason="graceful_shutdown")

    report = tool.collect(home)

    # The newer file belongs to another pid; the sentinel's own life ended cleanly.
    assert "exit_without_terminal_attribution" not in _codes(report)


def test_prior_watchdog_exit_is_carried_forward(tool, tmp_path):
    home = tmp_path / "profile"
    home.mkdir()
    _lifecycle(home, phase="running", pid=os.getpid(), started_at="2026-12-14T10:00:00+00:00",
               prior_exit_reason="shutdown_watchdog", prior_unclean_exit=True,
               prior_suspected_oom=True, prior_oom_kill_scope="cgroup")

    report = tool.collect(home)

    assert _codes(report) >= {"prior_watchdog_exit", "prior_unclean_exit", "gateway_running", "attribution_absent"}


@pytest.mark.parametrize("marker,expected", [
    ({"action": "drain", "requested_at": "2026-12-14T08:59:00+00:00", "principal": "ops-bot", "epoch": "boot-id:1111",
      "suppress_notification": True, "owner_token": "SECRET-TOKEN"}, "drain_marker_active"),
    ({"action": "drain", "requested_at": "2026-12-14T08:59:00+00:00", "epoch": "another-boot:2222"}, "drain_marker_stale"),
    ({"action": "drain", "requested_at": "2026-12-13T08:59:00+00:00", "epoch": "boot-id:1111"}, "drain_marker_stale"),
])
def test_drain_marker_states(tool, tmp_path, monkeypatch, marker, expected):
    home = tmp_path / "profile"
    home.mkdir()
    (home / ".drain_request.json").write_text(json.dumps(marker), encoding="utf-8")
    monkeypatch.setattr(tool, "current_instantiation_epoch", lambda: "boot-id:1111")

    report = tool.collect(home, now=NOW)

    assert expected in _codes(report)
    assert report["drain_marker"]["owned"] is bool(marker.get("owner_token"))
    assert "SECRET-TOKEN" not in json.dumps(report)


def test_unparseable_marker_reads_as_an_active_drain(tool, tmp_path):
    home = tmp_path / "profile"
    home.mkdir()
    (home / ".drain_request.json").write_text("{not json", encoding="utf-8")

    report = tool.collect(home)

    assert report["drain_marker"]["parseable"] is False
    assert "drain_marker_active" in _codes(report)


def test_drain_owner_lock_without_marker_keeps_intake_closed(tool, tmp_path, monkeypatch, capsys):
    home = tmp_path / "profile"
    home.mkdir()
    monkeypatch.setattr(tool, "drain_owner_lock_held", lambda _home: True)

    assert "drain_owner_without_marker" in _codes(tool.collect(home), "warn")
    assert tool.main(["--home", str(home)]) == 1
    assert "drain-owner lock=HELD" in capsys.readouterr().out


def test_owner_lock_probe_never_creates_the_lock_and_sees_a_live_owner(tool, tmp_path):
    fcntl = pytest.importorskip("fcntl")
    home = tmp_path / "profile"
    home.mkdir()
    lock = tool.drain_owner_lock_path(home)
    assert not lock.exists()
    assert tool.drain_owner_lock_held(home) is False
    assert not lock.exists(), "the probe created the lock file"

    lock.parent.mkdir(parents=True, exist_ok=True)
    lock.touch()
    fd = os.open(lock, os.O_RDWR)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        assert tool.drain_owner_lock_held(home) is True
        fcntl.flock(fd, fcntl.LOCK_UN)
        assert tool.drain_owner_lock_held(home) is False
    finally:
        os.close(fd)


def test_residual_census_counts_registration_and_states_its_bounds(tool, tmp_path):
    home = tmp_path / "profile"
    home.mkdir()
    children = [{"pid": 100 + index, "ppid": GENERATION["pid"], "name": f"worker{index}", "state": "S",
                 "start_ticks": 5000 + index, "command": "python" if index % 2 else "node",
                 "registered": index % 2 == 0, "argv": "SECRET-ARGV"} for index in range(64)]
    children.append({"pid": 999, "command": "sh"})
    artifact = home / "logs" / "gateway-shutdown-children.json"
    artifact.parent.mkdir(parents=True)
    artifact.write_text(json.dumps({"ts": NOW, "phase": "before_identity_release",
                                    "deadline_remaining_s": 0.04, "self_pid": GENERATION["pid"],
                                    "children": children, "omissions": ["residual_truncated:3"]}), encoding="utf-8")

    report = tool.collect(home, now=NOW)

    residual = report["residual_children"]
    assert residual["count"] == 65 and residual["registered"] == 32 and residual["unregistered"] == 32
    assert residual["registration_unknown"] == 1
    assert residual["commands"] == {"node": 32, "python": 32, "sh": 1}
    assert residual["omissions"] == ["residual_truncated:3"]
    assert residual["ts"] == "2026-12-14T09:00:00+00:00"
    assert "argv" not in residual["children"][0]
    assert _codes(report) >= {"residual_children", "residual_census_bounded"}


def test_watchdog_headers_are_read_and_stack_sections_ignored(tool, tmp_path):
    home = tmp_path / "profile"
    home.mkdir()
    log = home / "logs" / "gateway-shutdown-watchdog.log"
    log.parent.mkdir(parents=True)
    header = {"event": "shutdown_watchdog_fired", "pid": 4242, "delay_s": 95.0, "fired_at": "2026-12-14T09:01:35+00:00",
              "monitored_loop_thread_name": "MainThread", "unlisted": "SECRET",
              "snapshot": {"work_attribution": {"counts": {"agent": 1, "cron": 0, "api": 0, "total": 1},
                                                "attribution_complete": True, "omissions": []},
                           "argv": "SECRET", "phase_elapsed_s": 95.2, "restart_requested": False,
                           "draining": True, "running": True, "active_agents": 1,
                           "active_cron_jobs": 0, "active_api_runs": 0}}
    log.write_text(json.dumps(header) + "\n--- faulthandler dump ---\n  File \"/secret/path.py\", line 1\n"
                  + json.dumps({"event": "loop_liveness_kill", "pid": 4242, "delay_s": 10.0}) + "\nnot json {\n",
                  encoding="utf-8")

    report = tool.collect(home)

    assert [entry["event"] for entry in report["watchdog"]] == ["shutdown_watchdog_fired", "loop_liveness_kill"]
    first = report["watchdog"][0]
    assert first["work_attribution"]["counts"] == {"agent": 1, "cron": 0, "api": 0, "total": 1}
    assert first["state"] == {"restart_requested": False, "draining": True, "running": True, "active_agents": 1,
                              "active_cron_jobs": 0, "active_api_runs": 0, "phase_elapsed_s": 95.2}
    assert first["monitored_loop_thread_name"] == "MainThread"
    assert "SECRET" not in json.dumps(report)
    assert "watchdog_dump_present" in _codes(report, "warn")


def test_runtime_status_and_lifecycle_are_allowlisted(tool, tmp_path):
    home = tmp_path / "profile"
    home.mkdir()
    (home / "gateway_state.json").write_text(json.dumps({
        "pid": 4242, "gateway_state": "stopped", "exit_reason": "graceful_shutdown", "active_agents": 0,
        "updated_at": "2026-12-14T09:00:04+00:00", "code_sha": "cae58536", "argv": ["--token=SECRET-ARGV"],
        "error_message": "/home/SECRET/path", "scheduler": {"status": "running", "writer_pid": 4242, "secret": "x"},
        "platforms": {"telegram": {"state": "connected", "token": "SECRET"}, "api_server": {"state": "disconnected"}},
    }), encoding="utf-8")
    _lifecycle(home, phase="exited", pid=4242, exit_reason="graceful_shutdown", argv="SECRET",
               profile_home="/home/SECRET")

    report = tool.collect(home, now=NOW + 10)

    assert report["runtime_status"]["platforms"] == {"api_server": {"state": "disconnected"},
                                                     "telegram": {"state": "connected"}}
    assert report["runtime_status"]["scheduler"] == {"status": "running"}
    assert report["runtime_status"]["age_s"] == 6.0
    assert report["lifecycle"]["phase"] == "exited"
    assert "SECRET" not in json.dumps(report)


def test_identifiers_are_opt_in(tool, tmp_path, capsys):
    home = _clean_home(tmp_path)
    _write_life(home, [_record(sequence=1, phase="forced_forward", counts={"agent": 1, "cron": 1, "api": 0},
                               units=[AGENT_UNIT, CRON_UNIT], recorded_at="2026-12-14T09:10:00+00:00")],
                generation=dict(GENERATION, pid=4343, invocation_id="later-life"))

    aggregate = tool.collect(home)
    assert "units" not in aggregate["drain_attribution"]["lives"][0]["last_busy"]
    assert SECRET not in json.dumps(aggregate) and "job-SECRET" not in json.dumps(aggregate)

    identified = tool.collect(home, identifiers=True)
    units = identified["drain_attribution"]["lives"][0]["last_busy"]["units"]
    assert {unit["category"] for unit in units} == {"agent", "cron"}
    assert {unit["session_key"] for unit in units if unit["category"] == "agent"} == {SECRET}
    assert {unit["job_id"] for unit in units if unit["category"] == "cron"} == {"job-SECRET"}
    assert "forced_forward" in _codes(identified, "warn")

    assert tool.main(["--home", str(home), "--identifiers"]) == 1
    assert SECRET in capsys.readouterr().out


def test_lives_limit_keeps_inventory_totals(tool, tmp_path):
    home = tmp_path / "profile"
    home.mkdir()
    for index in range(3):
        generation = dict(GENERATION, pid=4000 + index, invocation_id=f"life-{index}")
        _write_life(home, [_record(sequence=1, phase="clean_exit", counts={"agent": 0, "cron": 0, "api": 0},
                                   recorded_at=f"2026-12-1{index}T09:00:00+00:00", generation=generation)],
                    generation=generation)

    report = tool.collect(home, lives=2)

    assert report["drain_attribution"]["files"] == 3 and report["drain_attribution"]["lives_total"] == 3
    assert [life["pid"] for life in report["drain_attribution"]["lives"]] == [4002, 4001]


def test_cli_exit_status_and_json_output(tool, tmp_path, monkeypatch, capsys):
    missing = tmp_path / "absent"
    assert tool.main(["--home", str(missing)]) == 2
    assert "cannot read home" in capsys.readouterr().err

    home = tmp_path / "profile"
    home.mkdir()
    _lifecycle(home, phase="running", pid=4242, started_at="2026-12-14T09:00:00+00:00")
    monkeypatch.setattr(tool, "_pid_alive", lambda _pid: False)
    assert tool.main(["--home", str(home), "--json"]) == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["schema"] == "hermes-gateway-diagnostics/v1"
    assert [report["home"] for report in payload["homes"]] == [str(home)]
    assert "unclean_exit" in _codes(payload["homes"][0], "warn")

    with pytest.raises(SystemExit) as exc:
        tool.main(["--lives", "0"])
    assert exc.value.code == 2


def test_default_home_is_hermes_home_then_the_account_home(tool, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(Path.home() / "from-env"))
    assert tool._homes(type("Args", (), {"home": None})()) == [Path.home() / "from-env"]
    monkeypatch.delenv("HERMES_HOME")
    assert tool._homes(type("Args", (), {"home": None})()) == [Path("~/.hermes")]


def test_reads_evidence_written_by_the_gateway_writers(source, tool, tmp_path):
    """Parity: the gateway's real recorder and residual collector produce what the reader parses."""
    attribution = importlib.import_module("gateway.drain_attribution")
    residual = importlib.import_module("gateway.shutdown_residual_children")
    home = tmp_path / "profile"
    home.mkdir()
    generation = attribution.DrainGeneration(pid=4242, process_start_ticks="987654",
                                             invocation_id="invocation-abc", instantiation_epoch="boot-id:1111")
    recorder = attribution.DrainAttributionRecorder(home=home, generation=generation, owner_probe=lambda _g: True)
    results = [
        recorder.record(phase="drain_start", counts={"agent": 1, "cron": 0, "api": 0}, units=[AGENT_UNIT]),
        recorder.record(phase="pre_timeout", counts={"agent": 1, "cron": 0, "api": 0}, units=[AGENT_UNIT]),
        recorder.record(phase="cleanup_incomplete", counts={"agent": 1, "cron": 0, "api": 0}, units=[AGENT_UNIT]),
    ]
    assert [result.status for result in results] == ["persisted"] * 3
    residual.capture_residual_children(
        phase="before_identity_release", deadline_remaining=0.04,
        remaining_pids_fn=lambda: [os.getpid(), os.getppid()], registered_pids_fn=list,
        artifact_path=home / "logs" / "gateway-shutdown-children.json",
    )
    _lifecycle(home, phase="exited", pid=4242, exit_code=1, exit_reason="shutdown_watchdog")
    watchdog = importlib.import_module("gateway.shutdown_watchdog")
    watchdog._write_watchdog_dump(
        home / "logs" / "gateway-shutdown-watchdog.log", delay_s=95.0, event="shutdown_watchdog_fired",
        loop_thread_id=threading.get_ident(),
        snapshot={"work_attribution": {"counts": {"agent": 1, "cron": 0, "api": 0, "total": 1},
                                       "attribution_complete": True, "omissions": []},
                  "restart_requested": False, "draining": True, "running": True, "active_agents": 1,
                  "active_cron_jobs": 0, "active_api_runs": 0, "restart_drain_timeout": 180.0,
                  "launchd_exit_timeout_s": None, "active_deferred_agent_workers": 0, "phase_elapsed_s": 95.2},
    )

    report = tool.collect(home, identifiers=True)

    life = report["drain_attribution"]["lives"][0]
    assert life["file"] == results[0].path.name
    assert life["records"] == 3 and life["digest_failures"] == 0 and life["sequence_gaps"] == []
    assert life["name_matches_generation"] is True
    assert [phase["phase"] for phase in life["phases"]] == ["drain_start", "pre_timeout", "cleanup_incomplete"]
    assert life["terminal_phase"] == "cleanup_incomplete"
    assert life["last_busy"]["units"][0]["session_key"] == SECRET
    assert report["residual_children"]["count"] == 1 and report["residual_children"]["omissions"] == []
    assert report["residual_children"]["registered"] == 0
    dump = report["watchdog"][0]
    assert dump["event"] == "shutdown_watchdog_fired" and dump["delay_s"] == 95.0
    assert dump["work_attribution"] == {"counts": {"agent": 1, "cron": 0, "api": 0, "total": 1},
                                        "attribution_complete": True, "omissions": []}
    assert dump["state"]["phase_elapsed_s"] == 95.2 and dump["state"]["draining"] is True
    assert dump["monitored_loop_thread_name"] == threading.current_thread().name
    assert _codes(report, "warn") >= {"cleanup_incomplete", "watchdog_exit", "residual_children"}
    assert not (_codes(report, "warn") & {"attribution_digest_mismatch", "attribution_sequence_gap",
                                          "attribution_generation_mismatch", "attribution_unreadable",
                                          "attribution_schema_unsupported"})
