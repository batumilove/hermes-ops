"""Compare a live gateway with a private baseline and its updater receipt."""

import argparse
import json
import os
from pathlib import Path
import re
import subprocess
import sys


def observe(identity, status, supervisor_pid):
    generation = (identity["pid"], identity["start_time"])
    if not all(generation) or generation != (status["pid"], status["start_time"]):
        raise ValueError("gateway generation changed")
    if supervisor_pid != generation[0] or status["gateway_state"] != "running" or status["restart_requested"]:
        raise ValueError("gateway not stable")
    scheduler = status["scheduler"]
    if scheduler["status"] != "running" or scheduler["writer_pid"] != supervisor_pid:
        raise ValueError("scheduler unavailable or stale")
    profiles = sorted(status["served_profiles"])
    adapters = []
    for name, row in status["platforms"].items():
        if (row.get("writer_pid"), row.get("writer_start_time")) != generation:
            continue
        if row["state"] != "connected" or row.get("needs_attention"):
            raise ValueError("adapter not ready")
        adapters.append(name)
    if not profiles or not adapters:
        raise ValueError("missing profile or adapter evidence")
    return dict(generation=list(generation), sha=identity["code_sha"],
                profiles=profiles, adapters=sorted(adapters))


def capture(path, live, receipt):
    # A first install has no update history. Only the new receipt proves the update.
    previous = receipt["update_id"] if receipt is not None else None
    with os.fdopen(os.open(path, os.O_EXCL | os.O_CREAT | os.O_WRONLY, 0o600), "w") as stream:
        json.dump(dict(live, receipt=previous), stream)


def verify(before, after, receipt, target):
    if not re.fullmatch("[a-f0-9]{40}", target) or target == before["sha"]:
        raise ValueError("expected a new full commit")
    if before["generation"] == after["generation"] or after["sha"] != target:
        raise ValueError("gateway generation did not advance to target")
    if any(before[k] != after[k] for k in ("profiles", "adapters")):
        raise ValueError("served profiles or adapters changed")
    if (receipt is None or receipt["outcome"] != "success" or not receipt["update_id"]
            or receipt["update_id"] == before["receipt"]
            or receipt["pre_update"]["sha"] != before["sha"]
            or receipt["post_update"]["sha"] != target):
        raise ValueError("receipt does not confirm this update")
    if receipt["pm_sync_outcome"] != "ok" or receipt["pm_exit_code"] != 0:
        raise ValueError("dependency synchronization failed")
    restart = receipt["gateway_restart"]
    if (restart["killed_pids"] != [] or restart["failed_units"] != []
            or restart["incomplete"] is not False or restart["phase_error"] not in (None, "")):
        raise ValueError("restart was forced or incomplete")
    if not any(row.get("pid") == after["generation"][0] and row.get("code_sha") == target
               and row.get("state") == "current" for row in receipt["fleet"]):
        raise ValueError("receipt does not identify the live gateway")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("baseline", type=Path)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--capture", action="store_true")
    mode.add_argument("--target")
    args = parser.parse_args()
    from gateway.control_socket import query_gateway_control
    from hermes_constants import get_hermes_home
    from hermes_cli.update_receipt import read_latest_receipt
    from hermes_cli._subprocess_compat import process_start_time_stdlib

    home = get_hermes_home()
    identity, status = (query_gateway_control(home, verb, timeout=5) for verb in ("identify", "status"))
    pid = int(subprocess.check_output(["systemctl", "--user", "show", "hermes-gateway.service",
                                       "-p", "MainPID", "--value"], timeout=5))
    live = observe(identity, status, pid)
    if process_start_time_stdlib(pid) != live["generation"][1]:
        raise ValueError("supervisor process start time mismatch")
    receipt = read_latest_receipt()
    if args.capture:
        capture(args.baseline, live, receipt)
    else:
        verify(json.loads(args.baseline.read_text()), live, receipt, args.target)
    print(f"Healthy profiles={len(live['profiles'])} adapters={len(live['adapters'])}")


if __name__ == "__main__":
    try:
        main()
    except (OSError, subprocess.SubprocessError, KeyError, TypeError, ValueError, AttributeError) as error:
        sys.exit(f"Update evidence unavailable or inconsistent: {error}")
