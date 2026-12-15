"""Exercise the service boundary without access to a real user manager."""

import json
import os
from pathlib import Path
import stat
import subprocess
import sys

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "scripts/regression/suite.py"


@pytest.fixture
def invoke(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("PATH", f"{tmp_path}:{os.environ['PATH']}")
    stub = tmp_path / "systemd-run"
    stub.write_text('#!/bin/sh\nprintf "%s\\n" "$@" > submission\nexit "${SUBMIT:-0}"\n')
    stub.chmod(0o700)
    probe = tmp_path / "systemctl"
    probe.write_text('#!/bin/sh\necho "${STATE:-inactive}"\n')
    probe.chmod(0o700)

    def call(*argv):
        return subprocess.run([sys.executable, "-I", SCRIPT, *argv], cwd=tmp_path,
                              text=True, capture_output=True, check=False)
    return call


@pytest.mark.parametrize("code", [0, 17])
def test_independent_submission_and_durable_status(invoke, tmp_path, monkeypatch, code):
    literal = "$HOME %i ; echo hello"
    command = [sys.executable, "-c",
               f"import sys; print(sys.argv[1]); print('err',file=sys.stderr); sys.exit({code})", literal]
    submitted = invoke("start", "--", *command)
    assert submitted.returncode == 0, submitted.stderr
    key = submitted.stdout.strip()
    run = tmp_path / ".local/state/hermes-suites" / key
    args = (tmp_path / "submission").read_text().splitlines()
    assert {"--user", "--collect", "--service-type=exec", "--property=Restart=no",
            "--unit=hermes-suite-" + key + ".service", "--property=UMask=0077",
            "--working-directory=" + str(tmp_path)} <= set(args)
    assert not {"--wait", "--scope", "--pipe", literal}.intersection(args)
    assert stat.S_IMODE(run.stat().st_mode) == 0o700
    assert invoke("status", key).returncode != 0
    monkeypatch.setenv("STATE", "active")
    assert invoke("status", key).stdout.strip() == "running"
    worker = args[args.index("--") + 1:]
    assert subprocess.run(worker, cwd=tmp_path, check=False).returncode == code
    assert subprocess.run(worker, cwd=tmp_path, capture_output=True, check=False).returncode != 0
    assert sorted((run / "output.log").read_text().splitlines()) == sorted([literal, "err"])
    for name in ("command.json", "output.log", "result.json"):
        assert stat.S_IMODE((run / name).stat().st_mode) == 0o600
    assert invoke("status", key).returncode == code
    assert json.loads((run / "result.json").read_text())["state"] == ("failed" if code else "passed")


def test_launch_failure_and_invalid_requests(invoke, monkeypatch):
    assert invoke("status", "../other").returncode != 0
    assert invoke("start", "--", "relative").returncode != 0
    monkeypatch.setenv("SUBMIT", "1")
    submission = invoke("start", "--", "/missing/program")
    assert submission.returncode != 0
    assert invoke("status", submission.stdout.strip()).returncode != 0
    monkeypatch.setenv("SUBMIT", "0")
    key = invoke("start", "--", "/missing/program").stdout.strip()
    assert invoke("_run", key).returncode == 127
    assert invoke("status", key).stdout.strip() == "launch-error 127"
