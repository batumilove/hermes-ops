"""Read the Hermes gateway's persisted shutdown evidence and report what a drain or exit did.

The gateway only WRITES this evidence, under a shutdown deadline, and never reads it back:
drain-attribution records (``state/gateway-drain-attribution/*.jsonl``), the residual-cgroup
census (``logs/gateway-shutdown-children.json``), the shutdown-watchdog dump
(``logs/gateway-shutdown-watchdog.log``), the lifecycle sentinel
(``state/gateway.lifecycle.json``) and the drain marker. Reporting on it lives here, outside
the gateway process, where nothing competes with the drain for the event loop.

Read-only and standard-library only: nothing here writes into a profile, contacts a gateway
or sends anything anywhere. Default output is aggregate — counts, phases and integrity
verdicts — because these reports get pasted into tickets. Work identifiers (session keys,
session, job, execution, run and request ids) appear only with ``--identifiers``.

    python gateway_diagnostics.py                      # HERMES_HOME, or ~/.hermes
    python gateway_diagnostics.py --home /opt/data --json
    python gateway_diagnostics.py --identifiers --lives 2

Exit status: 0 no warning, 1 at least one warning finding, 2 the evidence could not be read.
"""
from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import os
import sys
import time
from datetime import UTC, datetime
from itertools import islice
from pathlib import Path
from typing import Any

SCHEMA = "hermes-gateway-diagnostics/v1"
ATTRIBUTION_SCHEMA_VERSION = 1
ATTRIBUTION_DIR = ("state", "gateway-drain-attribution")
RESIDUAL_ARTIFACT = ("logs", "gateway-shutdown-children.json")
WATCHDOG_LOG = ("logs", "gateway-shutdown-watchdog.log")
LIFECYCLE_SENTINEL = ("state", "gateway.lifecycle.json")
RUNTIME_STATUS = ("gateway_state.json",)
CLEAN_SHUTDOWN_MARKER = (".clean_shutdown",)
DRAIN_MARKER = (".drain_request.json",)
# Mirrors gateway.drain_control: a marker older than this is ignored by the gateway.
DRAIN_REQUEST_MAX_AGE_SECONDS = 3600.0
TERMINAL_PHASES = frozenset({"clean_exit", "cleanup_incomplete"})
WATCHDOG_EXIT_REASONS = frozenset({"loop_liveness_watchdog", "shutdown_watchdog"})
UNIT_IDENTITY_FIELDS = ("session_key", "session_id", "job_id", "execution_id", "run_id", "request_id")
RESIDUAL_RECORD_FIELDS = ("pid", "ppid", "name", "state", "start_ticks", "command", "registered")
LIFECYCLE_FIELDS = (
    "phase", "pid", "pidns", "start_time", "started_at", "create_time", "exit_code", "exit_reason",
    "exited_at", "prior_unclean_exit", "prior_suspected_oom", "prior_oom_kill_seen",
    "prior_oom_kill_scope", "prior_exit_reason", "prior_host_memory_pressure", "host_memory_pressure",
)
RUNTIME_STATUS_FIELDS = (
    "pid", "start_time", "gateway_state", "exit_reason", "restart_requested", "active_agents",
    "updated_at", "code_sha", "code_version", "needs_attention",
)
WATCHDOG_HEADER_FIELDS = ("event", "pid", "delay_s", "fired_at", "monitored_loop_thread_id", "monitored_loop_thread_name")
# The dump nests the runner's snapshot under ``snapshot``: counts and flags only, never identifiers.
WATCHDOG_STATE_FIELDS = (
    "restart_requested", "draining", "running", "active_agents", "active_cron_jobs", "active_api_runs",
    "restart_drain_timeout", "launchd_exit_timeout_s", "active_deferred_agent_workers", "phase_elapsed_s",
)


def _read_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return None


def _read_object(path: Path) -> dict[str, Any]:
    value = _read_json(path)
    return value if isinstance(value, dict) else {}


def _pick(value: Any, keys: tuple[str, ...]) -> dict[str, Any]:
    return {key: value[key] for key in keys if isinstance(value, dict) and key in value}


def _parse_iso(raw: Any) -> datetime | None:
    if not isinstance(raw, str) or not raw:
        return None
    try:
        parsed = datetime.fromisoformat(raw)
    except ValueError:
        return None
    return parsed.replace(tzinfo=UTC) if parsed.tzinfo is None else parsed


def _iso(epoch: float | None) -> str | None:
    return None if epoch is None else datetime.fromtimestamp(epoch, UTC).isoformat()


def _canonical(payload: Any) -> bytes:
    # The writer's exact canonical form: sorted keys, no spaces, non-JSON values as str.
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")


def expected_attribution_name(generation: dict[str, Any]) -> str:
    digest = hashlib.sha256(_canonical(generation)).hexdigest()[:16]
    return f"gateway-{generation.get('pid')}-{digest}.jsonl"


def record_digest(record: dict[str, Any]) -> str | None:
    """``record_sha256`` recomputed over every other key; None when the record carries none."""
    if "record_sha256" not in record:
        return None
    body = {key: value for key, value in record.items() if key != "record_sha256"}
    return hashlib.sha256(_canonical(body)).hexdigest()


def _summarize_units(units: list[dict[str, Any]], *, identifiers: bool) -> dict[str, Any]:
    by_category: dict[str, int] = {}
    by_work_class: dict[str, int] = {}
    blocking = 0
    identities: list[dict[str, Any]] = []
    for unit in units:
        category = str(unit.get("category") or "unknown")
        work_class = str(unit.get("work_class") or "unknown")
        by_category[category] = by_category.get(category, 0) + 1
        by_work_class[work_class] = by_work_class.get(work_class, 0) + 1
        blocking += int(bool(unit.get("drain_blocking")))
        if identifiers:
            identity = {"category": category, "work_class": work_class, "phase": unit.get("phase")}
            identity.update(_pick(unit, UNIT_IDENTITY_FIELDS))
            identities.append(identity)
    summary: dict[str, Any] = {
        "total": len(units), "by_category": by_category, "by_work_class": by_work_class,
        "drain_blocking": blocking,
    }
    if identifiers:
        summary["units"] = identities
    return summary


def _int_counts(record: dict[str, Any]) -> dict[str, int]:
    counts = record.get("counts")
    if not isinstance(counts, dict):
        return {}
    return {key: value for key, value in counts.items()
            if isinstance(value, int) and not isinstance(value, bool)}


def read_attribution_file(path: Path, *, identifiers: bool) -> dict[str, Any]:
    """Verify one life's JSONL: digests, sequence, generation and the phase timeline."""
    life: dict[str, Any] = {
        "file": path.name, "pid": None, "invocation_id": None, "instantiation_epoch": None,
        "records": 0, "unreadable_lines": 0, "unsupported_schema_lines": 0,
        "digest_failures": 0, "generation_mismatch_lines": 0, "name_matches_generation": None,
        "sequence_gaps": [], "sequence_gap_count": 0, "sequence_out_of_order": False,
        "phases": [], "terminal_phase": None,
        "peak_work": {"agent": 0, "cron": 0, "api": 0, "total": 0}, "first_recorded_at": None,
        "last_recorded_at": None, "last_busy": None, "duration_s": None,
    }
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeError):
        life["unreadable_lines"] = 1
        return life
    generation: dict[str, Any] | None = None
    sequences: list[int] = []
    first_ts = last_ts = None
    for line in lines:
        if not line.strip():
            continue
        try:
            record = json.loads(line)
        except ValueError:
            record = None
        if not isinstance(record, dict):
            life["unreadable_lines"] += 1
            continue
        if record.get("schema_version") != ATTRIBUTION_SCHEMA_VERSION:
            life["unsupported_schema_lines"] += 1
            continue
        if generation is None:
            generation = record.get("generation") if isinstance(record.get("generation"), dict) else None
            if generation is not None:
                life["pid"] = generation.get("pid")
                life["invocation_id"] = generation.get("invocation_id")
                life["instantiation_epoch"] = generation.get("instantiation_epoch")
                life["name_matches_generation"] = expected_attribution_name(generation) == path.name
        elif record.get("generation") != generation:
            life["generation_mismatch_lines"] += 1
        recomputed = record_digest(record)
        if recomputed is None or recomputed != record.get("record_sha256"):
            life["digest_failures"] += 1
        sequence = record.get("sequence")
        if type(sequence) is not int or sequence < 1:
            life["unreadable_lines"] += 1
            continue
        sequences.append(sequence)
        recorded_at = _parse_iso(record.get("recorded_at"))
        if recorded_at is not None:
            stamp = recorded_at.timestamp()
            first_ts = stamp if first_ts is None else min(first_ts, stamp)
            last_ts = stamp if last_ts is None else max(last_ts, stamp)
        counts = _int_counts(record)
        for key in ("agent", "cron", "api", "total"):
            life["peak_work"][key] = max(life["peak_work"][key], counts.get(key, 0))
        if not isinstance(record.get("omissions", []), list) or not isinstance(record.get("units", []), list):
            life["unreadable_lines"] += 1
            continue
        omissions = [str(item)[:128] for item in record.get("omissions") or []]
        phase = str(record.get("phase") or "")[:64]
        life["phases"].append({
            "sequence": sequence, "phase": phase, "recorded_at": record.get("recorded_at"),
            "counts": counts, "attribution_complete": bool(record.get("attribution_complete")) and not omissions,
            "omissions": omissions,
        })
        units = [unit for unit in record.get("units") or [] if isinstance(unit, dict)]
        if counts.get("total", 0) > 0 or units:
            life["last_busy"] = {
                "sequence": sequence, "phase": phase, "recorded_at": record.get("recorded_at"),
                **_summarize_units(units, identifiers=identifiers),
            }
    life["records"] = len(life["phases"])
    life["first_recorded_at"] = _iso(first_ts)
    life["last_recorded_at"] = _iso(last_ts)
    life["duration_s"] = None if first_ts is None or last_ts is None else round(last_ts - first_ts, 3)
    if sequences:
        observed = set(sequences)
        missing = (number for number in range(1, max(sequences) + 1) if number not in observed)
        life["sequence_gaps"] = list(islice(missing, 64))
        life["sequence_gap_count"] = max(sequences) - len(observed)
        life["sequence_out_of_order"] = sequences != sorted(observed)
    if life["phases"] and life["phases"][-1]["phase"] in TERMINAL_PHASES:
        life["terminal_phase"] = life["phases"][-1]["phase"]
    return life


def read_attribution_dir(home: Path, *, identifiers: bool, lives: int) -> dict[str, Any]:
    directory = home.joinpath(*ATTRIBUTION_DIR)
    inventory: dict[str, Any] = {
        "files": 0, "bytes": 0, "oldest": None, "newest": None, "unreadable_files": 0,
        "records": 0, "digest_failures": 0, "unreadable_lines": 0, "lives_total": 0, "lives": [],
    }
    try:
        paths = sorted(directory.glob("*.jsonl"))
    except OSError:
        return inventory
    parsed: list[dict[str, Any]] = []
    oldest = newest = None
    for path in paths:
        try:
            stat = path.stat()
        except OSError:
            inventory["unreadable_files"] += 1
            continue
        inventory["files"] += 1
        inventory["bytes"] += stat.st_size
        oldest = stat.st_mtime if oldest is None else min(oldest, stat.st_mtime)
        newest = stat.st_mtime if newest is None else max(newest, stat.st_mtime)
        life = read_attribution_file(path, identifiers=identifiers)
        if life["records"] == 0 and life["unreadable_lines"]:
            inventory["unreadable_files"] += 1
        inventory["records"] += life["records"]
        inventory["digest_failures"] += life["digest_failures"]
        inventory["unreadable_lines"] += life["unreadable_lines"]
        parsed.append(life)
    inventory["oldest"] = _iso(oldest)
    inventory["newest"] = _iso(newest)
    parsed.sort(key=lambda life: (life["last_recorded_at"] or "", life["file"]), reverse=True)
    inventory["lives_total"] = len(parsed)
    inventory["lives"] = parsed[: max(0, lives)]
    return inventory


def latest_life(attribution: dict[str, Any], lifecycle: dict[str, Any] | None) -> dict[str, Any] | None:
    """The life the lifecycle sentinel names, else the most recently recorded one."""
    lives = attribution["lives"]
    if lifecycle and isinstance(lifecycle.get("pid"), int):
        named = [life for life in lives if life["pid"] == lifecycle["pid"]]
        if named:
            return named[0]
    return lives[0] if lives else None


def read_residual(home: Path) -> dict[str, Any] | None:
    raw = _read_object(home.joinpath(*RESIDUAL_ARTIFACT))
    if not raw:
        return None
    children = [{key: child[key] for key in RESIDUAL_RECORD_FIELDS if key in child}
                for child in raw.get("children") or [] if isinstance(child, dict)]
    commands: dict[str, int] = {}
    registered = 0
    known_registration = 0
    for child in children:
        if "registered" in child:
            known_registration += 1
            registered += int(bool(child["registered"]))
        command = str(child.get("command") or "[unknown]")
        commands[command] = commands.get(command, 0) + 1
    ts = raw.get("ts")
    return {
        "ts": _iso(ts if isinstance(ts, (int, float)) else None), "phase": raw.get("phase"),
        "deadline_remaining_s": raw.get("deadline_remaining_s"), "self_pid": raw.get("self_pid"),
        "count": len(children), "registered": registered, "unregistered": known_registration - registered,
        "registration_unknown": len(children) - known_registration,
        "commands": dict(sorted(commands.items())),
        "omissions": [str(item)[:128] for item in raw.get("omissions") or []],
        "children": children,
    }


def read_watchdog(home: Path) -> list[dict[str, Any]]:
    """Every dump header in the append-only log; the stack sections are not report material."""
    headers: list[dict[str, Any]] = []
    try:
        lines = home.joinpath(*WATCHDOG_LOG).read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return headers
    for line in lines:
        if not line.startswith("{"):
            continue
        try:
            header = json.loads(line)
        except ValueError:
            continue
        if not isinstance(header, dict) or "event" not in header:
            continue
        snapshot = header.get("snapshot") if isinstance(header.get("snapshot"), dict) else {}
        work = snapshot.get("work_attribution") if isinstance(snapshot.get("work_attribution"), dict) else {}
        entry = _pick(header, WATCHDOG_HEADER_FIELDS)
        entry["state"] = _pick(snapshot, WATCHDOG_STATE_FIELDS)
        entry["work_attribution"] = {
            "counts": _pick(work.get("counts") or {}, ("agent", "cron", "api", "total")),
            "attribution_complete": bool(work.get("attribution_complete")),
            "omissions": [str(item)[:128] for item in work.get("omissions") or []],
        }
        headers.append(entry)
    return headers


def _pid_alive(pid: Any) -> bool | None:
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return None
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return None
    return True


def read_lifecycle(home: Path, *, now: float) -> dict[str, Any] | None:
    sentinel = _read_object(home.joinpath(*LIFECYCLE_SENTINEL))
    if not sentinel:
        return None
    report = _pick(sentinel, LIFECYCLE_FIELDS)
    reference = _parse_iso(sentinel.get("exited_at")) or _parse_iso(sentinel.get("started_at"))
    report["age_s"] = None if reference is None else round(now - reference.timestamp(), 1)
    report["pid_alive"] = _pid_alive(sentinel.get("pid")) if sentinel.get("phase") == "running" else None
    report["clean_shutdown_marker"] = home.joinpath(*CLEAN_SHUTDOWN_MARKER).exists()
    return report


def read_runtime_status(home: Path, *, now: float) -> dict[str, Any] | None:
    record = _read_object(home.joinpath(*RUNTIME_STATUS))
    if not record:
        return None
    report = _pick(record, RUNTIME_STATUS_FIELDS)
    updated_at = _parse_iso(record.get("updated_at"))
    report["age_s"] = None if updated_at is None else round(now - updated_at.timestamp(), 1)
    for section in ("scheduler", "session_store"):
        value = record.get(section)
        if isinstance(value, dict):
            report[section] = _pick(value, ("status", "provider"))
    platforms = record.get("platforms")
    if isinstance(platforms, dict):
        report["platforms"] = {
            str(name): _pick(state, ("state", "needs_attention"))
            for name, state in sorted(platforms.items()) if isinstance(state, dict)
        }
    return report


def current_instantiation_epoch() -> str:
    """``<boot_id>:<pid1_start_ticks>``: the gateway's identity of this container or VM."""
    boot_id = pid1_start = ""
    with contextlib.suppress(OSError):
        boot_id = Path("/proc/sys/kernel/random/boot_id").read_text(encoding="utf-8").strip()
    with contextlib.suppress(OSError, IndexError):
        pid1_start = Path("/proc/1/stat").read_text(encoding="utf-8").rsplit(")", 1)[1].split()[19]
    return f"{boot_id}:{pid1_start}" if (boot_id or pid1_start) else ""


def drain_owner_lock_path(home: Path) -> Path:
    """The lock a real drain owner holds; mirrors gateway.drain_control.drain_owner_lock_path."""
    canonical = home.expanduser().resolve(strict=False)
    name = f"hermes-gateway-drain-owner-{hashlib.sha256(os.fsencode(str(canonical))).hexdigest()[:16]}.lock"
    getuid = getattr(os, "getuid", None)
    runtime_dir = Path(f"/run/user/{getuid()}") if callable(getuid) else canonical
    try:
        usable = runtime_dir.is_dir() and os.access(runtime_dir, os.R_OK | os.W_OK | os.X_OK)
    except OSError:
        usable = False
    return (runtime_dir if usable else canonical) / name


def drain_owner_lock_held(home: Path) -> bool | None:
    """True while an activation controller owns the drain.

    The probe takes a SHARED lock, so it never blocks or disturbs an exclusive owner, and it never
    creates the lock file. None where the answer cannot be determined.
    """
    try:
        import fcntl
    except ImportError:
        return None
    try:
        fd = os.open(drain_owner_lock_path(home), os.O_RDONLY)
    except FileNotFoundError:
        return False
    except OSError:
        return None
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        except OSError:
            return None
        return False
    finally:
        os.close(fd)


def read_drain_marker(home: Path, *, now: float) -> dict[str, Any]:
    path = home.joinpath(*DRAIN_MARKER)
    present = path.exists()
    report: dict[str, Any] = {"present": present, "owner_lock_held": None}
    if not present:
        with contextlib.suppress(OSError):
            report["owner_lock_held"] = drain_owner_lock_held(home)
        return report
    marker = _read_object(path)
    requested_at = _parse_iso(marker.get("requested_at"))
    current_epoch, marker_epoch = current_instantiation_epoch(), marker.get("epoch")
    report.update({
        "action": marker.get("action"), "principal": marker.get("principal"),
        "requested_at": marker.get("requested_at"),
        "age_s": None if requested_at is None else round(now - requested_at.timestamp(), 1),
        "suppress_notification": bool(marker.get("suppress_notification")),
        "owned": bool(marker.get("owner_token")),
        "parseable": bool(marker),
        "epoch_matches": None if not (current_epoch and marker_epoch) else marker_epoch == current_epoch,
        "expired": requested_at is not None and now - requested_at.timestamp() > DRAIN_REQUEST_MAX_AGE_SECONDS,
    })
    return report


def _finding(findings: list[dict[str, Any]], severity: str, code: str, detail: str) -> None:
    findings.append({"severity": severity, "code": code, "detail": detail})


def _attribution_findings(report: dict[str, Any], findings: list[dict[str, Any]], *, gateway_live: bool) -> None:
    attribution = report["drain_attribution"]
    lives = attribution["lives"]
    if not attribution["files"]:
        _finding(findings, "info", "attribution_absent", "no drain-attribution evidence has been written in this home")
        return
    if attribution["digest_failures"]:
        _finding(findings, "warn", "attribution_digest_mismatch",
                 f"{attribution['digest_failures']} record(s) fail their record_sha256 check")
    if attribution["unreadable_files"] or attribution["unreadable_lines"]:
        _finding(findings, "warn", "attribution_unreadable",
                 f"{attribution['unreadable_files']} file(s) and {attribution['unreadable_lines']} line(s) "
                 "could not be parsed")
    incomplete = [phase for life in lives for phase in life["phases"] if not phase["attribution_complete"]]
    if incomplete:
        omissions = sorted({item for phase in incomplete for item in phase["omissions"]})
        _finding(findings, "warn", "attribution_incomplete",
                 f"{len(incomplete)} record(s) are incomplete: {', '.join(omissions[:6])}")
    for life in lives:
        if life["sequence_gaps"] or life["sequence_out_of_order"]:
            _finding(findings, "warn", "attribution_sequence_gap",
                     f"{life['file']}: {life['sequence_gap_count']} missing sequences; first 64: {life['sequence_gaps']}"
                     + (", out of order" if life["sequence_out_of_order"] else ""))
        if life["generation_mismatch_lines"] or life["name_matches_generation"] is False:
            _finding(findings, "warn", "attribution_generation_mismatch",
                     f"{life['file']}: records or the file name disagree on the gateway generation")
        if life["unsupported_schema_lines"]:
            _finding(findings, "warn", "attribution_schema_unsupported",
                     f"{life['file']}: {life['unsupported_schema_lines']} record(s) use an unknown schema")
    latest = latest_life(attribution, report["lifecycle"])
    if latest and latest["phases"] and latest["terminal_phase"] is None:
        if gateway_live:
            _finding(findings, "info", "attribution_open_live",
                     "the current life recorded drain phases without a terminal record and is still "
                     "running (a restart drain was cancelled or is in progress)")
        else:
            _finding(findings, "warn", "exit_without_terminal_attribution",
                     f"{latest['file']}: no terminal drain-attribution record, so the shutdown was forced "
                     "(SIGKILL, OOM, watchdog) or the bounded evidence write failed")
    if latest and latest["terminal_phase"] == "cleanup_incomplete":
        _finding(findings, "warn", "cleanup_incomplete",
                 "the latest life ended with cleanup_incomplete: its shutdown budget was exhausted")
    forced = sum(1 for life in lives for phase in life["phases"] if phase["phase"] == "forced_forward")
    if forced:
        _finding(findings, "warn", "forced_forward",
                 f"{forced} record(s) forced interrupted work forward in the shown lives")
    _finding(findings, "info", "attribution_retained",
             f"{attribution['files']} file(s), {attribution['bytes']} bytes since {attribution['oldest']}; "
             "nothing prunes this directory")


def collect(home: Path, *, identifiers: bool = False, lives: int = 10, now: float | None = None) -> dict[str, Any]:
    now = time.time() if now is None else now
    home = Path(home).expanduser()
    lifecycle = read_lifecycle(home, now=now)
    gateway_live = bool(lifecycle and lifecycle.get("phase") == "running" and lifecycle.get("pid_alive"))
    report: dict[str, Any] = {
        "schema": SCHEMA, "home": str(home), "generated_at": _iso(now), "identifiers": identifiers,
        "lifecycle": lifecycle, "runtime_status": read_runtime_status(home, now=now),
        "drain_marker": read_drain_marker(home, now=now),
        "residual_children": read_residual(home), "watchdog": read_watchdog(home),
        "drain_attribution": read_attribution_dir(home, identifiers=identifiers, lives=lives),
        "gateway_live": gateway_live,
    }
    findings: list[dict[str, Any]] = []
    if lifecycle is None:
        _finding(findings, "info", "lifecycle_absent", "no gateway life has claimed this home")
    elif lifecycle.get("phase") == "running":
        if gateway_live:
            _finding(findings, "info", "gateway_running", f"gateway pid {lifecycle.get('pid')} is running")
        else:
            _finding(findings, "warn", "unclean_exit",
                     f"the last gateway life (pid {lifecycle.get('pid')}) died without marking its exit")
    elif lifecycle.get("phase") == "exited":
        if lifecycle.get("exit_reason") in WATCHDOG_EXIT_REASONS:
            _finding(findings, "warn", "watchdog_exit", f"exit was forced by {lifecycle.get('exit_reason')}")
        elif lifecycle.get("clean_shutdown_marker"):
            _finding(findings, "ok", "clean_exit", f"exited {lifecycle.get('exit_reason') or 'cleanly'}")
        else:
            _finding(findings, "warn", "exited_without_clean_marker",
                     f"exited ({lifecycle.get('exit_reason')}) without the .clean_shutdown marker")
    if lifecycle and lifecycle.get("prior_exit_reason"):
        _finding(findings, "warn", "prior_watchdog_exit",
                 f"the life before this one was killed by {lifecycle['prior_exit_reason']}")
    if lifecycle and lifecycle.get("prior_unclean_exit"):
        _finding(findings, "warn", "prior_unclean_exit", "the life before this one ended uncleanly")
    marker = report["drain_marker"]
    if marker["present"]:
        if not marker["parseable"]:
            _finding(findings, "info", "drain_marker_active",
                     "a drain marker is present but unparseable; the gateway treats it as an active drain")
        elif marker["epoch_matches"] is False or marker["expired"]:
            _finding(findings, "info", "drain_marker_stale",
                     "a drain marker is present but stale (another instantiation or past max age); "
                     "the gateway ignores it, so remove it")
        else:
            _finding(findings, "info", "drain_marker_active",
                     f"drain requested by {marker['principal'] or 'unknown'} {marker['age_s']}s ago; "
                     "new turns are refused until it is cancelled")
    elif marker["owner_lock_held"]:
        _finding(findings, "warn", "drain_owner_without_marker",
                 "the drain-owner lock is held with no marker: intake stays closed until that "
                 "controller releases it")
    if report["watchdog"]:
        latest = report["watchdog"][-1]
        _finding(findings, "warn", "watchdog_dump_present",
                 f"{latest.get('event')} at {latest.get('fired_at')} (pid {latest.get('pid')}) left a "
                 f"stack dump in {WATCHDOG_LOG[-1]}")
    residual = report["residual_children"]
    if residual and residual["count"]:
        _finding(findings, "warn", "residual_children",
                 f"{residual['count']} process(es) were still in the gateway cgroup at {residual['phase']} "
                 f"({residual['unregistered']} not in the tool registry)")
        if residual["omissions"]:
            _finding(findings, "info", "residual_census_bounded",
                     f"the residual census is bounded: {', '.join(residual['omissions'])}")
    _attribution_findings(report, findings, gateway_live=gateway_live)
    report["findings"] = findings
    return report


def _fmt_age(seconds: Any) -> str:
    if not isinstance(seconds, (int, float)):
        return "?"
    if seconds < 90:
        return f"{seconds:.0f}s ago"
    if seconds < 5400:
        return f"{seconds / 60:.0f}m ago"
    if seconds < 172800:
        return f"{seconds / 3600:.1f}h ago"
    return f"{seconds / 86400:.1f}d ago"


def _fmt_time(iso: Any) -> str:
    parsed = _parse_iso(iso)
    return parsed.strftime("%Y-%m-%dT%H:%M:%S") if parsed else "?"


def _render_attribution(attribution: dict[str, Any], lines: list[str]) -> None:
    shown = f"  (showing {len(attribution['lives'])} of {attribution['lives_total']} lives)" if attribution["lives_total"] else ""
    lines.append(f"drain attribution: {attribution['files']} file(s), {attribution['records']} record(s), "
                 f"{attribution['bytes']} bytes, newest {attribution['newest'] or '-'}{shown}")
    for life in attribution["lives"]:
        flags = []
        if life["digest_failures"]:
            flags.append(f"digest FAIL={life['digest_failures']}")
        if life["sequence_gaps"] or life["sequence_out_of_order"]:
            flags.append(f"sequence gaps={life['sequence_gaps']}")
        if life["generation_mismatch_lines"] or life["name_matches_generation"] is False:
            flags.append("generation MISMATCH")
        if life["unreadable_lines"] or life["unsupported_schema_lines"]:
            flags.append(f"unreadable={life['unreadable_lines'] + life['unsupported_schema_lines']}")
        peak = life["peak_work"]
        lines.append(f"  life pid={life['pid']} inv={life['invocation_id'] or '-'}  {life['file']}  "
                     f"{life['records']} record(s) over {life['duration_s'] if life['duration_s'] is not None else '?'}s  "
                     f"peak agent={peak['agent']} cron={peak['cron']} api={peak['api']}  "
                     f"terminal={life['terminal_phase'] or 'none'}" + (f"  [{' '.join(flags)}]" if flags else ""))
        for phase in life["phases"]:
            counts = phase["counts"]
            notes = "" if phase["attribution_complete"] else f"  INCOMPLETE: {', '.join(phase['omissions']) or 'unattributed'}"
            lines.append(f"    {phase['phase']:<18} seq={phase['sequence']}  {_fmt_time(phase['recorded_at'])[11:]}  "
                         f"total={counts.get('total', 0)} (agent={counts.get('agent', 0)} "
                         f"cron={counts.get('cron', 0)} api={counts.get('api', 0)}){notes}")
        busy = life["last_busy"]
        if busy and busy["total"]:
            classes = ", ".join(f"{name}={count}" for name, count in sorted(busy["by_work_class"].items()))
            lines.append(f"    last busy work ({busy['phase']}, seq={busy['sequence']}): {busy['total']} unit(s), "
                         f"{busy['drain_blocking']} drain-blocking: {classes}")
            for unit in busy.get("units", [])[:32]:
                identity = " ".join(f"{key}={unit[key]}" for key in UNIT_IDENTITY_FIELDS if unit.get(key))
                lines.append(f"      - {unit['category']} {identity}")
            if len(busy.get("units", [])) > 32:
                lines.append(f"      ... {len(busy['units']) - 32} more")


def render(report: dict[str, Any]) -> str:
    lines = [f"gateway diagnostics  home={report['home']}  generated={report['generated_at']}"]
    lifecycle = report["lifecycle"]
    if lifecycle is None:
        lines.append("lifecycle: no sentinel (this home has never run a gateway)")
    elif lifecycle.get("phase") == "running":
        alive = lifecycle.get("pid_alive")
        state = {True: "running", False: "died without marking its exit (unclean)", None: "running (pid liveness unknown)"}[alive]
        lines.append(f"lifecycle: {state}  pid={lifecycle.get('pid')}  started {_fmt_time(lifecycle.get('started_at'))}")
    else:
        lines.append(f"lifecycle: {lifecycle.get('phase')}  exit_reason={lifecycle.get('exit_reason')}  "
                     f"exit_code={lifecycle.get('exit_code')}  pid={lifecycle.get('pid')}  "
                     f"exited {_fmt_time(lifecycle.get('exited_at'))}  "
                     f".clean_shutdown={'yes' if lifecycle.get('clean_shutdown_marker') else 'no'}")
    if lifecycle and (lifecycle.get("prior_exit_reason") or lifecycle.get("prior_unclean_exit")):
        lines.append(f"  previous life: {lifecycle.get('prior_exit_reason') or 'unclean exit'}"
                     + (f" (suspected OOM, {lifecycle.get('prior_oom_kill_scope')})"
                        if lifecycle.get("prior_suspected_oom") else ""))
    status = report["runtime_status"]
    if status:
        platforms = ", ".join(f"{name}={state.get('state')}" for name, state in status.get("platforms", {}).items())
        lines.append(f"runtime status: {status.get('gateway_state')}  pid={status.get('pid')}  "
                     f"active_agents={status.get('active_agents')}  updated {_fmt_age(status.get('age_s'))}  "
                     f"code={status.get('code_sha') or '?'}"
                     + (f"  scheduler={status['scheduler'].get('status')}" if status.get("scheduler") else "")
                     + (f"\n  platforms: {platforms}" if platforms else ""))
    else:
        lines.append("runtime status: none")
    marker = report["drain_marker"]
    if marker["present"]:
        if not marker["parseable"]:
            state = "ACTIVE (unparseable; the gateway fails toward draining)"
        elif marker["epoch_matches"] is False or marker["expired"]:
            state = "stale (ignored by the gateway)"
        else:
            state = "ACTIVE"
        lines.append(f"drain marker: {state}  action={marker.get('action')}  by={marker.get('principal')}  "
                     f"requested {_fmt_age(marker.get('age_s'))}  owned={marker.get('owned')}  "
                     f"suppress_notification={marker.get('suppress_notification')}")
    else:
        lock = marker.get("owner_lock_held")
        lines.append("drain marker: absent" + (f"  drain-owner lock={'HELD' if lock else 'free'}" if lock is not None else ""))
    _render_attribution(report["drain_attribution"], lines)
    residual = report["residual_children"]
    if residual is None:
        lines.append("residual children: no artifact (the last shutdown wrote none, or nothing remained)")
    else:
        lines.append(f"residual children: {residual['count']} at {residual['phase']} ({_fmt_time(residual['ts'])}; "
                     f"{residual['registered']} registered, {residual['unregistered']} unregistered)  "
                     f"deadline_remaining={residual['deadline_remaining_s']}")
        for command, count in residual["commands"].items():
            lines.append(f"    {command} x{count}")
        if residual["omissions"]:
            lines.append(f"    census bounded: {', '.join(residual['omissions'])}")
    if report["watchdog"]:
        lines.append(f"watchdog: {len(report['watchdog'])} dump(s) in {WATCHDOG_LOG[-1]}")
        for header in report["watchdog"][-3:]:
            work = header["work_attribution"]
            state = header.get("state", {})
            lines.append(f"    {header.get('event')} at {header.get('fired_at')} after {header.get('delay_s')}s "
                         f"(pid {header.get('pid')}, elapsed {state.get('phase_elapsed_s')}s): work {work['counts']}"
                         + (f" incomplete={work['omissions']}" if work["omissions"] else ""))
    else:
        lines.append("watchdog: no dump")
    lines.append("findings:")
    lines.extend(f"  {finding['severity'].upper():<4} {finding['code']}: {finding['detail']}" for finding in report["findings"])
    return "\n".join(lines)


def _homes(args: argparse.Namespace) -> list[Path]:
    if args.home:
        return [Path(value) for value in args.home]
    return [Path(os.environ.get("HERMES_HOME") or "~/.hermes")]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Report on a Hermes gateway's persisted shutdown evidence.")
    parser.add_argument("--home", action="append", help="HERMES_HOME to read (repeatable; default HERMES_HOME or ~/.hermes)")
    parser.add_argument("--json", action="store_true", help="machine-readable report")
    parser.add_argument("--identifiers", action="store_true",
                        help="include work identifiers (session keys/ids, job, execution, run and request ids)")
    parser.add_argument("--lives", type=int, default=10, help="most recent gateway lives to detail (default 10)")
    args = parser.parse_args(argv)
    if args.lives < 1:
        parser.error("--lives must be at least 1")
    reports = []
    for home in _homes(args):
        if not home.expanduser().is_dir():
            print(f"cannot read home: {home}", file=sys.stderr)
            return 2
        reports.append(collect(home, identifiers=args.identifiers, lives=args.lives))
    if args.json:
        print(json.dumps({"schema": SCHEMA, "homes": reports}, sort_keys=True, indent=2))
    else:
        for index, report in enumerate(reports):
            if index:
                print()
            print(render(report))
    return 1 if any(finding["severity"] == "warn" for report in reports for finding in report["findings"]) else 0


if __name__ == "__main__":
    raise SystemExit(main())
