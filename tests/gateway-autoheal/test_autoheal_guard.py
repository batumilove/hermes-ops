"""Test against temporary Git directories and a harmless watchdog only."""

import fcntl
import hashlib
import os
from pathlib import Path
import runpy
import select
import shlex
import signal
import subprocess
import sys

import pytest

GUARD = Path(__file__).resolve().parents[2] / "scripts/gateway-autoheal/autoheal_guard.py"


@pytest.fixture
def fixture(tmp_path):
    work = tmp_path.resolve()
    home = work / "test profile"
    home.mkdir()
    source = work / "source"
    subprocess.run(["git", "init", "-q", str(source)], check=True)
    # Mimic a linked checkout without needing a commit, hooks or a real remote.
    linked = work / "worktree"
    linked.mkdir()
    gitdir = source / ".git/worktrees/example"
    gitdir.mkdir(parents=True)
    (linked / ".git").write_text(f"gitdir: {gitdir}\n")
    (gitdir / "commondir").write_text("../..\n")
    (gitdir / "gitdir").write_text(f"{linked}/.git\n")
    (gitdir / "HEAD").write_text("ref: refs/heads/example\n")
    profile = hashlib.sha256(os.fsencode(home)).hexdigest()[:16]
    locks = [
        source / ".git/hermes-update.lock",
        home / ".lifecycle_transaction_lease.lock",
        home / f"hermes-gateway-drain-owner-{profile}.lock",
    ]
    for lock in locks:
        lock.touch(mode=0o600)
    watchdog = work / "tick"
    watchdog.write_text("printf 'tick\\n' >> ran\nexit 17\n")
    watchdog.chmod(0o700)

    def run(script=None, *, expected=None, background=False):
        if script is not None:
            watchdog.write_text(script)
        digest = expected or hashlib.sha256(watchdog.read_bytes()).hexdigest()
        args = [sys.executable, "-IB", str(GUARD), "--home", str(home),
                "--source", str(linked), "--watchdog", str(watchdog), "--sha256", digest]
        env = {"PATH": "/usr/bin:/bin", "HOME": str(home),
               "GIT_DIR": str(work / "unrelated")}
        if background:
            return subprocess.Popen(args, cwd=work, env=env, text=True,
                                    stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        return subprocess.run(args, cwd=work, capture_output=True, text=True, timeout=10, env=env)
    return work, home, locks, watchdog, run


@pytest.mark.parametrize("index", range(3))
def test_defers_then_runs_once_and_propagates_status(fixture, index):
    work, _, locks, _, run = fixture
    with locks[index].open() as handle:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        result = run()
        assert result.returncode == 0 and "deferred" in result.stdout and not result.stderr
        assert not (work / "ran").exists()
    assert run().returncode == 17
    assert (work / "ran").read_text() == "tick\n"


@pytest.mark.parametrize("name", [".lifecycle_transaction_lease.json",
                                 ".hermes-update-in-progress", ".drain_request.json"])
def test_orphaned_record_is_reported_and_preserved(fixture, name):
    work, home, _, _, run = fixture
    record = home / name
    record.write_text("private contents")
    result = run()
    assert result.returncode == 1 and "ALERT" in result.stderr
    assert "private contents" not in result.stderr
    assert record.read_text() == "private contents" and not (work / "ran").exists()


@pytest.mark.parametrize("index", range(3))
def test_missing_or_symlink_lock_is_never_created_or_followed(fixture, index):
    work, _, locks, _, run = fixture
    path = locks[index]
    path.unlink()
    missing = run()
    assert missing.returncode == 1 and not path.exists()
    assert f"{path.name} missing" in missing.stderr and str(work) not in missing.stderr
    path.symlink_to(locks[index - 1])
    unsafe = run()
    assert unsafe.returncode == 1 and path.name in unsafe.stderr
    assert not (work / "ran").exists()


def test_checkout_error_identifies_git_without_leaking_private_paths(fixture):
    work, _, _, _, run = fixture
    (work / "worktree/.git").write_text("gitdir: /private/path-that-does-not-exist\n")
    result = run()
    assert result.returncode == 1
    # Git versions differ in how they describe a missing gitdir. An unknown
    # diagnostic must use the sanitized exit code, never the original text.
    assert any(f"git rev-parse failed ({reason})" in result.stderr
               for reason in ("not a git repository", "exit 128"))
    assert "/private/" not in result.stderr and str(work) not in result.stderr
    assert not (work / "ran").exists()


@pytest.mark.parametrize(("diagnostic", "reason"), [
    (b"fatal: not a git repository: /private/checkout", "not a git repository"),
    (b"fatal: unexpected error with /private/checkout", "exit 128"),
])
def test_git_diagnostics_only_expose_approved_reasons(monkeypatch, tmp_path, diagnostic, reason):
    guard = runpy.run_path(str(GUARD))

    def fail(command, **kwargs):
        raise subprocess.CalledProcessError(128, command, stderr=diagnostic)

    monkeypatch.setattr(subprocess, "check_output", fail)
    with pytest.raises(guard["InvalidBinding"]) as error:
        guard["checkout_lock"](tmp_path)
    assert str(error.value) == f"git rev-parse failed ({reason})"


def test_unexpected_git_errors_do_not_leak_repository_data(fixture):
    work, _, _, _, run = fixture
    (work / "source/.git/config").write_text("[invalid private details\n")
    result = run()
    assert result.returncode == 1 and "git rev-parse" in result.stderr
    assert "private details" not in result.stderr and str(work) not in result.stderr
    assert not (work / "ran").exists()


@pytest.mark.parametrize("index", range(3))
def test_lock_with_additional_link_blocks_tick(fixture, index):
    work, _, locks, _, run = fixture
    os.link(locks[index], work / "extra")
    result = run()
    assert result.returncode == 1 and locks[index].name in result.stderr
    assert not (work / "ran").exists()


def test_untrusted_watchdog_mode(fixture):
    work, _, _, watchdog, run = fixture
    watchdog.chmod(0o722)
    assert run().returncode == 1
    assert not (work / "ran").exists()


def test_verified_bytes_are_required_even_when_the_mode_is_correct(fixture):
    work, _, _, watchdog, run = fixture
    reviewed = hashlib.sha256(watchdog.read_bytes()).hexdigest()
    result = run("touch ran\n", expected=reviewed)
    assert result.returncode == 1 and "digest" in result.stderr
    assert not (work / "ran").exists()


def test_concurrent_shared_checkout_reader_does_not_disable_recovery(fixture):
    work, _, locks, _, run = fixture
    with locks[0].open() as handle:
        fcntl.flock(handle, fcntl.LOCK_SH)
        assert run().returncode == 17
    assert (work / "ran").read_text() == "tick\n"


def test_quiet_healthy_tick(fixture):
    _, _, _, _, run = fixture
    result = run("exit 0\n")
    assert result.returncode == 0 and result.stdout == result.stderr == ""


@pytest.mark.parametrize("sig", [signal.SIGTERM, signal.SIGKILL])
def test_surviving_watchdog_keeps_all_locks_after_guard_exit(fixture, sig):
    work, _, locks, _, run = fixture
    fifo = work / "release"
    os.mkfifo(fifo, 0o600)
    script = """echo ready
IFS= read -r -t 8 reply < release || exit 2
echo "tick $reply"
"""
    with open(fifo, "r+b", buffering=0) as release, run(script, background=True) as guard:
        try:
            assert select.select([guard.stdout], [], [], 5)[0]
            assert guard.stdout.readline() == "ready\n"
            guard.send_signal(sig)
            assert guard.wait(timeout=3) == -sig
            for path in locks:
                with path.open() as contender, pytest.raises(BlockingIOError):
                    fcntl.flock(contender, fcntl.LOCK_EX | fcntl.LOCK_NB)
        finally:
            release.write(b"finished\n")
            stdout, stderr = guard.communicate(timeout=10)
    assert (stdout, stderr) == ("tick finished\n", "")
    for path in locks:
        with path.open() as contender:
            fcntl.flock(contender, fcntl.LOCK_EX | fcntl.LOCK_NB)


def test_locks_held_during_child_and_released_on_exit(fixture):
    work, _, locks, _, run = fixture
    probe = work / "probe.py"
    probe.write_text(
        "import fcntl, sys\n"
        "for path in sys.argv[1:]:\n"
        "    with open(path) as handle:\n"
        "        try: fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)\n"
        "        except BlockingIOError: continue\n"
        "        raise SystemExit(3)\n"
    )
    result = run("exec " + shlex.join([sys.executable, "-IB", str(probe), *map(str, locks)]))
    assert result.returncode == 0, result.stderr
    for path in locks:
        with path.open() as handle:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
