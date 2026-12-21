"""Run one existing systemd watchdog tick only outside Hermes maintenance.

Linux, git-backed checkouts. The service binds the home, install root and
reviewed watchdog digest. This wrapper never installs, starts or stops a unit.
"""
from __future__ import annotations

import argparse
import fcntl
import hashlib
import os
import stat
import subprocess
import sys
import tempfile
from contextlib import ExitStack
from pathlib import Path

MARKERS = (
    ".lifecycle_transaction_lease.json",
    ".hermes-update-in-progress",
    ".drain_request.json",
)


class InvalidBinding(Exception):
    pass


def open_owned(stack: ExitStack, path: Path) -> int:
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError as exc:
        raise InvalidBinding(f"{path.name} missing") from exc
    except OSError as exc:
        raise InvalidBinding(f"{path.name} open failed, errno {exc.errno}") from exc
    stack.callback(os.close, fd)
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_nlink != 1:
        raise InvalidBinding(path.name)
    return fd


def checkout_lock(root: Path) -> Path:
    # An installed worktree and the other worktrees of that repository all
    # coordinate via the common Git directory, never <worktree>/.git/.
    try:
        output = subprocess.check_output(
            ["/usr/bin/git", "-C", str(root), "rev-parse", "--path-format=absolute",
             "--show-toplevel", "--git-common-dir"],
            env={"PATH": "/usr/bin:/bin", "GIT_CONFIG_NOSYSTEM": "1",
                 "GIT_CONFIG_GLOBAL": "/dev/null", "LC_ALL": "C"},
            timeout=5, stderr=subprocess.PIPE,
        )
    except subprocess.CalledProcessError as exc:
        # Stderr may contain private paths or arbitrary config values.
        reasons = (b"not a git repository", b"bad config line",
                   b"detected dubious ownership", b"invalid gitfile format")
        detail = next((s.decode() for s in reasons if s in exc.stderr),
                      f"exit {exc.returncode}")
        raise InvalidBinding(f"git rev-parse failed ({detail})") from exc
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise InvalidBinding(f"git rev-parse failed ({type(exc).__name__})") from exc
    common = os.fsdecode(output).splitlines()
    if len(common) != 2 or Path(common[0]) != root or not Path(common[1]).is_absolute():
        raise InvalidBinding("checkout")
    return Path(common[1]) / "hermes-update.lock"


def tick(home: Path, source: Path, watchdog: Path, sha256: str) -> int:
    if any(not path.is_absolute() or path.resolve(strict=True) != path
           for path in (home, source, watchdog)):
        raise InvalidBinding("paths")
    profile = hashlib.sha256(os.fsencode(home)).hexdigest()[:16]
    # The gateway requires this canonical fallback in every drain transaction,
    # even when the transient XDG_RUNTIME_DIR lock is also available.
    locks = (
        (checkout_lock(source), fcntl.LOCK_SH),
        (home / ".lifecycle_transaction_lease.lock", fcntl.LOCK_EX),
        (home / f"hermes-gateway-drain-owner-{profile}.lock", fcntl.LOCK_SH),
    )
    with ExitStack() as stack:
        held = []
        for path, mode in locks:
            fd = open_owned(stack, path)
            try:
                fcntl.flock(fd, mode | fcntl.LOCK_NB)
            except BlockingIOError:
                print("autoheal deferred while Hermes maintenance owns a lock")
                return 0
            held.append((fd, path))
        # Marks left after their writer died need explicit reconciliation.
        # Never delete, expire, trust, or print the contents of any mark.
        for marker in MARKERS:
            try:
                (home / marker).lstat()
            except FileNotFoundError:
                continue
            raise InvalidBinding(marker)
        fd = open_owned(stack, watchdog)
        info = os.fstat(fd)
        if info.st_mode & 0o022 or not info.st_mode & stat.S_IXUSR or not 0 < info.st_size <= 65536:
            raise InvalidBinding("watchdog mode or size")
        script = os.read(fd, 65537)
        if hashlib.sha256(script).hexdigest() != sha256:
            raise InvalidBinding("watchdog digest")
        if any(not os.path.samestat(os.fstat(fd), path.lstat()) for fd, path in held):
            raise InvalidBinding("lock changed")
        # Preload the verified script so killing the guard cannot truncate a
        # pipe mid-command. Bash inherits the same open file descriptions,
        # keeping every flock even if only the guard receives SIGTERM/SIGKILL.
        with tempfile.TemporaryFile() as commands:
            commands.write(script)
            commands.seek(0)
            return subprocess.run(
                ["/bin/bash", "-s"], stdin=commands, check=False,
                pass_fds=tuple(lock_fd for lock_fd, _ in held),
                env={key: value for key, value in os.environ.items() if key in (
                    "HOME", "USER", "LANG", "DBUS_SESSION_BUS_ADDRESS", "XDG_RUNTIME_DIR",
                    "GATEWAY_AUTOHEAL_STALE_SECS",
                )} | {"PATH": "/usr/bin:/bin"},
            ).returncode


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("home", "source", "watchdog"):
        parser.add_argument("--" + name, required=True, type=Path)
    parser.add_argument("--sha256", required=True)
    args = parser.parse_args()
    try:
        return tick(args.home, args.source, args.watchdog, args.sha256)
    except (InvalidBinding, OSError, subprocess.SubprocessError, RuntimeError) as exc:
        detail = str(exc) if isinstance(exc, InvalidBinding) else type(exc).__name__
        print(f"ALERT autoheal blocked, verify maintenance ownership and binding ({detail})", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
