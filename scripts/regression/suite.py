"""Run a trusted suite outside the gateway's service and retain its result."""

import argparse
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import uuid


def root():
    return Path.home() / ".local/state/hermes-suites"


def save(path, data):
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(data) + "\n", encoding="utf-8")
    temporary.replace(path)


def unit(run):
    return f"hermes-suite-{run.name}.service"


def start(command):
    if not command or not Path(command[0]).is_absolute():
        raise ValueError("supply an absolute executable after --")
    run = root() / uuid.uuid4().hex
    run.mkdir(mode=0o700, parents=True)
    save(run / "command.json", command)
    (run / "output.log").touch(mode=0o600)
    # Print before submission so a lost client can reconcile an ambiguous launch.
    print(run.name, flush=True)
    subprocess.run([
        "systemd-run", "--user", "--quiet", "--collect", "--service-type=exec",
        "--expand-environment=no", "--unit=" + unit(run),
        "--property=UMask=0077", "--property=Restart=no",
        "--working-directory=" + str(Path.cwd()), "--",
        sys.executable, "-I", str(Path(__file__).resolve()), "_run", run.name,
    ], check=True)


def execute(run):
    with (run / "output.log").open("ab") as log:
        command = json.loads((run / "command.json").read_text(encoding="utf-8"))
        try:
            result = subprocess.run(command, stdin=subprocess.DEVNULL,
                                    stdout=log, stderr=subprocess.STDOUT, check=False)
        except OSError as exc:
            log.write(f"Unable to launch suite: {exc}\n".encode())
            receipt = {"state": "launch-error", "exit": 127}
        else:
            code = result.returncode
            receipt = {"state": "passed" if code == 0 else "failed",
                       "exit": code if code >= 0 else 128 - code}
    save(run / "result.json", receipt)
    return receipt["exit"]


def status(run):
    receipt = run / "result.json"
    if not receipt.exists():
        probe = subprocess.run(
            ["systemctl", "--user", "is-active", unit(run)],
            capture_output=True, text=True, check=False,
        )
        # A short suite can finish and disappear during the query.
        if not receipt.exists():
            if probe.returncode == 0 and probe.stdout.strip() == "active":
                print("running")
                return 3
            print("unknown: no final receipt and no confirmed active unit")
            return 1
    result = json.loads(receipt.read_text(encoding="utf-8"))
    print(result["state"], result["exit"])
    return result["exit"]


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["start", "status", "_run"])
    parser.add_argument("args", nargs="*")
    args = parser.parse_args()
    if args.action == "start":
        try:
            start(args.args)
        except (ValueError, OSError, subprocess.CalledProcessError) as exc:
            parser.error(str(exc))
        return 0
    if len(args.args) != 1 or not re.fullmatch("[0-9a-f]{32}", args.args[0]):
        parser.error("expected one suite ID")
    run = root() / args.args[0]
    if args.action == "status":
        return status(run)
    # Refuse duplicate execution even if a service is restarted manually.
    (run / "started").touch(exist_ok=False)
    return execute(run)


if __name__ == "__main__":
    sys.exit(main())
