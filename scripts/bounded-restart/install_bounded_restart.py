"""Install the sealed bounded restart controller for the account that runs the gateway.

This directory at a reviewed commit is the package: ``hermes_bounded_restart.py``,
``SOURCE.json`` and this installer. The installer places one content-addressed
release under a user-owned prefix and points ``current`` at it::

    <prefix>/releases/<sha256[:12]>/hermes_bounded_restart.py
    <prefix>/releases/<sha256[:12]>/SOURCE.json
    <prefix>/releases/<sha256[:12]>/SHA256SUMS
    <prefix>/current -> releases/<sha256[:12]>

A manifest seals ``controller.sha256`` over the executing bytes, so a release is
never overwritten: a transaction that crashed after its restart commit recovers
only with the file that ran it, and that file stays at its content-addressed path.

This is not an updater. It never touches hermes-agent, ``HERMES_HOME``, a lifecycle
lease, a drain marker, systemd or the gateway, and it has no way to run a
transaction. It refuses root: the v1 backend is user systemd, so the controller
runs as the gateway's user, from a prefix that user owns.

    python install_bounded_restart.py --controller-sha256 REVIEWED_DIGEST --python GATEWAY_PYTHON [--package DIR] [--prefix DIR] [--check]
    python install_bounded_restart.py --verify [--prefix DIR]

Before writing anything, the installer proves that the package matches
``SOURCE.json``, that the reviewed digest is the package digest, and that the
gateway's interpreter executes the file and prints that same digest and imports
every borrowed gateway contract ``SOURCE.json`` names.
"""
from __future__ import annotations

import argparse
import ast
import hashlib
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

DEFAULT_PREFIX = Path("~/.local/libexec/hermes-bounded-restart")
PROBE_TIMEOUT_SECONDS = 120
_HEX = frozenset("0123456789abcdef")


class InstallBlocked(RuntimeError):
    """A fence stopped the install; nothing was written."""


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _require_sha256(value: Any, field: str) -> str:
    if not isinstance(value, str) or len(value) != 64 or not set(value) <= _HEX:
        raise InstallBlocked(f"{field} must be a lowercase SHA-256")
    return value


@dataclass(frozen=True)
class Package:
    directory: Path
    entry_point: str
    controller_sha256: str
    source_sha256: str
    contracts: dict[str, tuple[str, ...]]

    @property
    def controller(self) -> Path:
        return self.directory / self.entry_point

    @property
    def source(self) -> Path:
        return self.directory / "SOURCE.json"

    def checksums(self) -> str:
        return (
            f"{self.controller_sha256}  {self.entry_point}\n"
            f"{self.source_sha256}  SOURCE.json\n"
        )


def _require_str(value: Any, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise InstallBlocked(f"{field} must be a non-empty string")
    return value


def _controller_version(controller: Path) -> int:
    # Read the pinned literal without importing the package or creating bytecode.
    for node in ast.parse(controller.read_bytes()).body:
        if (isinstance(node, ast.Assign) and len(node.targets) == 1
                and isinstance(node.targets[0], ast.Name) and node.targets[0].id == "CONTROLLER_VERSION"
                and isinstance(node.value, ast.Constant) and type(node.value.value) is int):
            return node.value.value
    raise InstallBlocked("controller must declare a literal integer CONTROLLER_VERSION")


def load_package(directory: Path, *, reviewed_sha256: str) -> Package:
    """The package is consistent when SOURCE.json describes the bytes beside it."""
    reviewed_sha256 = _require_sha256(reviewed_sha256, "--controller-sha256")
    try:
        directory = directory.resolve(strict=True)
    except OSError as exc:
        raise InstallBlocked(f"package directory is unreachable: {directory}") from exc
    if not directory.is_dir():
        raise InstallBlocked("package must be a directory")
    try:
        source = json.loads((directory / "SOURCE.json").read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise InstallBlocked(f"cannot read SOURCE.json: {exc}") from exc
    if not isinstance(source, dict):
        raise InstallBlocked("SOURCE.json must be an object")
    entry_point = _require_str(source.get("entry_point"), "SOURCE.json entry_point")
    if "/" in entry_point or entry_point in {".", ".."}:
        raise InstallBlocked("SOURCE.json entry_point must be a file name")
    extracted = _require_sha256(source.get("extracted_sha256"), "SOURCE.json extracted_sha256")
    if extracted != reviewed_sha256:
        raise InstallBlocked("reviewed controller digest differs from SOURCE.json extracted_sha256")
    controller = directory / entry_point
    try:
        status = controller.lstat()
    except OSError as exc:
        raise InstallBlocked(f"cannot read {entry_point}: {exc}") from exc
    if not stat.S_ISREG(status.st_mode):
        raise InstallBlocked(f"{entry_point} must be a regular file")
    if _sha256(controller) != extracted:
        raise InstallBlocked(f"{entry_point} differs from SOURCE.json extracted_sha256")
    version = source.get("controller_version")
    if isinstance(version, bool) or not isinstance(version, int) or version < 1:
        raise InstallBlocked("SOURCE.json controller_version must be a positive integer")
    if _controller_version(controller) != version:
        raise InstallBlocked(f"{entry_point} CONTROLLER_VERSION differs from SOURCE.json controller_version")
    contracts: dict[str, tuple[str, ...]] = {}
    for item in source.get("host_contracts") or []:
        if not isinstance(item, dict):
            raise InstallBlocked("SOURCE.json host_contracts entries must be objects")
        symbols = tuple(
            _require_str(symbol, "SOURCE.json host_contracts symbol") for symbol in item.get("symbols") or []
        )
        contracts[_require_str(item.get("module"), "SOURCE.json host_contracts module")] = symbols
    if not contracts or not all(contracts.values()):
        raise InstallBlocked("SOURCE.json host_contracts must name a module and its symbols")
    return Package(
        directory=directory,
        entry_point=entry_point,
        controller_sha256=extracted,
        source_sha256=_sha256(directory / "SOURCE.json"),
        contracts=contracts,
    )


def _probe_env() -> dict[str, str]:
    # The gateway unit sets no PYTHON* variable, so the probe inherits none: what the
    # interpreter resolves comes from its own installation, exactly as under systemd.
    env = {"PYTHONDONTWRITEBYTECODE": "1"}
    for name in ("PATH", "HOME"):
        if os.environ.get(name):
            env[name] = os.environ[name]
    return env


def _run_interpreter(command: list[str], cwd: Path) -> subprocess.CompletedProcess[str]:
    # cwd is the package directory: ``python -c`` puts the working directory first on
    # sys.path, and a shell opened inside a source checkout would answer for the gateway.
    return subprocess.run(
        command,
        cwd=cwd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
        timeout=PROBE_TIMEOUT_SECONDS,
        env=_probe_env(),
    )


_CONTRACT_PROBE = """\
import importlib, sys
contracts = %s
missing = []
for module_name, symbols in contracts.items():
    try:
        module = importlib.import_module(module_name)
    except Exception as error:
        missing.append(f"{module_name}: {type(error).__name__}: {error}")
        continue
    missing.extend(f"{module_name}.{symbol}" for symbol in symbols if not callable(getattr(module, symbol, None)))
print("\\n".join(missing) or "ok")
sys.exit(1 if missing else 0)
"""


def _require_interpreter(python: Path) -> Path:
    if not python.is_absolute():
        raise InstallBlocked("--python must be an absolute path")
    # Not resolved on purpose: a venv's bin/python is a symlink whose name selects the venv.
    try:
        status = python.stat()
    except OSError as exc:
        raise InstallBlocked(f"--python is not an executable file: {exc}") from exc
    if not stat.S_ISREG(status.st_mode) or not os.access(python, os.X_OK):
        raise InstallBlocked("--python must be an executable file")
    return python


def _hermes_home() -> Path:
    configured = os.environ.get("HERMES_HOME")
    home = Path(configured) if configured else Path.home() / ".hermes"
    return home.expanduser().resolve()


def _require_prefix(prefix: Path) -> Path:
    prefix = prefix.expanduser()
    if not prefix.is_absolute():
        raise InstallBlocked("--prefix must be an absolute path")
    if os.path.islink(os.path.abspath(prefix)):
        raise InstallBlocked("--prefix must not be a symbolic link")
    prefix = prefix.resolve()
    if prefix == Path("/"):
        raise InstallBlocked("--prefix cannot be /")
    hermes_home = _hermes_home()
    if prefix == hermes_home or hermes_home in prefix.parents:
        raise InstallBlocked(f"--prefix must not live inside the Hermes home {hermes_home}")
    if prefix.exists():
        _require_owned_directory(prefix)
    current = prefix / "current"
    if current.exists() and not current.is_symlink():
        raise InstallBlocked(f"{current} exists and is not a symbolic link")
    return prefix


def _require_owned_directory(path: Path) -> None:
    status = path.lstat()
    if not stat.S_ISDIR(status.st_mode):
        raise InstallBlocked(f"{path} exists and is not a directory")
    if status.st_uid != os.geteuid():
        raise InstallBlocked(f"{path} is owned by another account")


def _fsync_directory(path: Path) -> None:
    descriptor = os.open(path, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _write_exclusive(path: Path, payload: bytes) -> None:
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
    with os.fdopen(descriptor, "wb") as handle:
        handle.write(payload)
        handle.flush()
        os.fsync(handle.fileno())


def _release_members(package: Package) -> dict[str, str]:
    """Every file a release holds, by name and digest."""
    return {
        package.entry_point: package.controller_sha256,
        "SOURCE.json": package.source_sha256,
        "SHA256SUMS": hashlib.sha256(package.checksums().encode("utf-8")).hexdigest(),
    }


def _require_release_intact(release: Path, package: Package) -> None:
    _require_owned_directory(release)
    for name, digest in _release_members(package).items():
        member = release / name
        try:
            status = member.lstat()
            content = member.read_bytes()
        except OSError as exc:
            raise InstallBlocked(f"installed {name} is unreadable; refusing to overwrite {release}") from exc
        if not stat.S_ISREG(status.st_mode) or hashlib.sha256(content).hexdigest() != digest:
            raise InstallBlocked(f"installed {name} differs from the package; refusing to overwrite {release}")


def _materialize_release(package: Package, releases: Path) -> Path:
    release = releases / package.controller_sha256[:12]
    if release.exists() or release.is_symlink():
        _require_release_intact(release, package)
        return release
    staging = Path(tempfile.mkdtemp(dir=releases, prefix=".staging-"))
    try:
        _write_exclusive(staging / package.entry_point, package.controller.read_bytes())
        _write_exclusive(staging / "SOURCE.json", package.source.read_bytes())
        _write_exclusive(staging / "SHA256SUMS", package.checksums().encode("utf-8"))
        _require_release_intact(staging, package)
        _fsync_directory(staging)
        if release.exists() or release.is_symlink():
            _require_release_intact(release, package)
        else:
            os.rename(staging, release)
    finally:
        if staging.exists():
            shutil.rmtree(staging)
    _fsync_directory(releases)
    return release


def _point_current(prefix: Path, release: Path) -> str:
    current = prefix / "current"
    if current.exists() and not current.is_symlink():
        raise InstallBlocked(f"{current} exists and is not a symbolic link")
    link = os.path.relpath(release, prefix)
    staging = prefix / f".current.{uuid.uuid4().hex}.tmp"
    os.symlink(link, staging)
    os.replace(staging, current)
    _fsync_directory(prefix)
    return link


def preflight(package: Package, python: Path, prefix: Path) -> dict[str, Any]:
    """Every fence, in the order that keeps process spawns last; raises before any write."""
    if os.geteuid() == 0:
        raise InstallBlocked(
            "run as the gateway's user, not root: the v1 backend is user systemd"
        )
    python = _require_interpreter(python)
    prefix = _require_prefix(prefix)
    seal = _run_interpreter([str(python), str(package.controller), "--print-controller-sha256"], package.directory)
    if seal.returncode != 0 or seal.stdout.strip() != package.controller_sha256:
        raise InstallBlocked(
            f"{python} did not print the package digest for {package.controller}: "
            f"{(seal.stdout.strip() or seal.stderr.strip())[:200]!r}"
        )
    probe = _run_interpreter(
        [str(python), "-c", _CONTRACT_PROBE % json.dumps(package.contracts, sort_keys=True)],
        package.directory,
    )
    if probe.returncode != 0:
        raise InstallBlocked(
            f"{python} cannot import the gateway contracts the controller borrows:\n"
            f"{(probe.stdout.strip() or probe.stderr.strip())[:2000]}"
        )
    return {"prefix": str(prefix), "python": str(python), "contracts": sorted(package.contracts)}


def install(package: Package, python: Path, prefix: Path, *, check_only: bool = False) -> dict[str, Any]:
    report = preflight(package, python, prefix)
    report.update(controller_sha256=package.controller_sha256, check_only=check_only)
    if check_only:
        return report
    prefix = Path(report["prefix"])
    for directory in (prefix, prefix / "releases"):
        if not directory.exists():
            directory.mkdir(mode=0o755, parents=True)
        _require_owned_directory(directory)
    release = _materialize_release(package, prefix / "releases")
    seal = _run_interpreter(
        [report["python"], str(release / package.entry_point), "--print-controller-sha256"], prefix
    )
    if seal.returncode != 0 or seal.stdout.strip() != package.controller_sha256:
        raise InstallBlocked("installed controller does not print its sealed digest")
    link = _point_current(prefix, release)
    report.update(release=str(release), current=str(prefix / "current"), current_target=link)
    return report


def verify(prefix: Path) -> dict[str, Any]:
    """Read-only report of the installed generation and every retained release."""
    prefix = prefix.expanduser()
    if not prefix.is_absolute():
        raise InstallBlocked("--prefix must be an absolute path")
    prefix = prefix.resolve()
    current = prefix / "current"
    if not current.is_symlink():
        raise InstallBlocked(f"{current} is not a symbolic link; nothing is installed")
    release = (prefix / os.readlink(current)).resolve()
    if release.parent != prefix / "releases" or not release.is_dir():
        raise InstallBlocked(f"{current} points outside {prefix / 'releases'}")
    try:
        source = json.loads((release / "SOURCE.json").read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise InstallBlocked(f"cannot read installed SOURCE.json: {exc}") from exc
    entry_point = _require_str(source.get("entry_point"), "installed SOURCE.json entry_point")
    pinned = _require_sha256(source.get("extracted_sha256"), "installed SOURCE.json extracted_sha256")
    installed = _sha256(release / entry_point)
    releases = {}
    for candidate in sorted((prefix / "releases").iterdir()):
        if candidate.is_dir() and not candidate.is_symlink() and (candidate / entry_point).is_file():
            releases[candidate.name] = _sha256(candidate / entry_point)
    return {
        "prefix": str(prefix),
        "current": str(current),
        "release": str(release),
        "controller_sha256": installed,
        "pinned_sha256": pinned,
        "ok": installed == pinned,
        "releases": releases,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--package", type=Path, default=Path(__file__).resolve().parent)
    parser.add_argument("--controller-sha256", help="the reviewed digest of the controller bytes")
    parser.add_argument("--python", type=Path, help="the gateway unit's interpreter, as an absolute path")
    parser.add_argument("--prefix", type=Path, default=DEFAULT_PREFIX)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--check", action="store_true", help="run every fence and write nothing")
    mode.add_argument("--verify", action="store_true", help="report the installed release and write nothing")
    args = parser.parse_args(argv)
    try:
        if args.verify:
            report = verify(args.prefix)
            print(json.dumps(report, sort_keys=True, indent=2))
            return 0 if report["ok"] else 2
        if args.controller_sha256 is None or args.python is None:
            parser.error("--controller-sha256 and --python are required unless --verify is used")
        package = load_package(args.package, reviewed_sha256=args.controller_sha256)
        report = install(package, args.python, args.prefix, check_only=args.check)
    except InstallBlocked as exc:
        print(f"BLOCKED: {exc}", file=sys.stderr)
        return 2
    except subprocess.TimeoutExpired as exc:
        print(f"BLOCKED: interpreter probe timed out: {exc}", file=sys.stderr)
        return 2
    except OSError as exc:
        print(f"BLOCKED: {exc}", file=sys.stderr)
        return 2
    print(f"controller_sha256 {report['controller_sha256']}")
    if args.check:
        print(f"check ok: {report['python']} executes the package and imports {', '.join(report['contracts'])}; nothing written")
        return 0
    for key in ("release", "current", "current_target", "prefix", "python"):
        print(f"{key} {report[key]}")
    print(f"seal {report['python']} {report['current']}/{package.entry_point} --print-controller-sha256")
    print("earlier releases are kept: a committed transaction recovers only with the bytes it was sealed for")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
