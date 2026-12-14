"""The installer places sealed bytes and nothing else.

The package under test is this directory copied into a temp tree; the "gateway
interpreter" is this test interpreter behind a wrapper that makes the borrowed
contracts importable. The probes run for real (``real_subprocess``), because the
seal they confirm is the executing bytes, which no scripted answer can prove.
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import stat
import sys
from pathlib import Path

import pytest

CONTROLLER = "hermes_bounded_restart.py"


def digest_of(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def stage(tmp_path: Path, name: str = "package") -> Path:
    """A later controller generation: the sealed bytes plus one line, re-pinned beside them."""
    staged = tmp_path / name
    staged.mkdir()
    for member in (CONTROLLER, "SOURCE.json"):
        shutil.copyfile(Path(__file__).resolve().parents[2] / "scripts" / "bounded-restart" / member, staged / member)
    return staged


def install_args(package: Path, python: Path, prefix: Path, reviewed: str) -> list[str]:
    return [
        "--package", str(package), "--controller-sha256", reviewed,
        "--python", str(python), "--prefix", str(prefix),
    ]


def test_package_matches_its_pin(installer, package, harness):
    loaded = installer.load_package(package, reviewed_sha256=harness.source_pin["extracted_sha256"])
    assert loaded.entry_point == CONTROLLER
    assert loaded.controller_sha256 == harness.source_pin["extracted_sha256"] == digest_of(package / CONTROLLER)
    assert loaded.contracts == {
        "gateway.lifecycle_lease": ("LifecycleLeaseBlocked", "acquire_lifecycle_lease"),
        "gateway.drain_control": ("acquire_drain_ownership", "read_drain_request"),
        "gateway.control_socket": ("query_gateway_control",),
    }
    assert loaded.checksums().splitlines() == [
        f"{loaded.controller_sha256}  {CONTROLLER}",
        f"{digest_of(package / 'SOURCE.json')}  SOURCE.json",
    ]


def test_installer_imports_only_the_standard_library(installer_path, harness):
    assert harness.import_roots(installer_path) - {"__future__"} <= sys.stdlib_module_names


def test_check_runs_every_fence_and_writes_nothing(
    installer, package, gateway_python, tmp_path, harness, real_subprocess, capsys
):
    prefix = tmp_path / "prefix"
    reviewed = harness.source_pin["extracted_sha256"]

    assert installer.main([*install_args(package, gateway_python.path, prefix, reviewed), "--check"]) == 0

    out = capsys.readouterr().out
    assert f"controller_sha256 {reviewed}" in out
    assert "imports gateway.control_socket, gateway.drain_control, gateway.lifecycle_lease; nothing written" in out
    assert not prefix.exists()


def test_default_prefix_on_fresh_home(installer, package, gateway_python, tmp_path, harness, real_subprocess, monkeypatch):
    home = tmp_path / "fresh"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    prefix = home / ".local/libexec/hermes-bounded-restart"
    args = ["--package", str(package), "--controller-sha256", harness.source_pin["extracted_sha256"],
            "--python", str(gateway_python.path)]
    assert installer.main([*args, "--check"]) == 0
    assert not (home / ".local").exists()
    assert installer.main(args) == 0
    assert (prefix / "current").is_symlink()
    assert installer.main(["--verify"]) == 0


def test_validation_leaves_package_unchanged(installer, tmp_path, harness, monkeypatch):
    directory = stage(tmp_path)
    monkeypatch.setattr(sys, "dont_write_bytecode", False)
    monkeypatch.setattr(sys, "pycache_prefix", None)
    installer.load_package(directory, reviewed_sha256=harness.source_pin["extracted_sha256"])
    assert {item.name for item in directory.iterdir()} == {CONTROLLER, "SOURCE.json"}


def test_probe_environment_carries_no_python_variables(installer, monkeypatch):
    for name in ("PYTHONPATH", "PYTHONHOME", "PYTHONSTARTUP", "PYTHONSAFEPATH", "HERMES_HOME"):
        monkeypatch.setenv(name, "/decoy")
    assert installer._probe_env() == {
        "PYTHONDONTWRITEBYTECODE": "1",
        "PATH": os.environ["PATH"],
        "HOME": os.environ["HOME"],
    }


def test_install_places_a_content_addressed_release_and_points_current_at_it(
    installer, package, gateway_python, tmp_path, harness, real_subprocess, capsys
):
    prefix = tmp_path / "prefix"
    reviewed = harness.source_pin["extracted_sha256"]
    args = install_args(package, gateway_python.path, prefix, reviewed)
    release = prefix / "releases" / reviewed[:12]

    assert installer.main(args) == 0

    out = capsys.readouterr().out
    current = prefix / "current"
    assert current.is_symlink() and os.readlink(current) == f"releases/{reviewed[:12]}"
    assert digest_of(current / CONTROLLER) == reviewed
    assert (release / CONTROLLER).read_bytes() == (package / CONTROLLER).read_bytes()
    assert (release / "SOURCE.json").read_bytes() == (package / "SOURCE.json").read_bytes()
    assert (release / "SHA256SUMS").read_text(encoding="utf-8") == (
        f"{reviewed}  {CONTROLLER}\n{digest_of(package / 'SOURCE.json')}  SOURCE.json\n"
    )
    assert {path.name: stat.S_IMODE(path.lstat().st_mode) for path in release.iterdir()} == {
        "SHA256SUMS": 0o644,
        "SOURCE.json": 0o644,
        CONTROLLER: 0o644,
    }
    assert sorted(path.name for path in prefix.iterdir()) == ["current", "releases"]
    assert f"seal {gateway_python.path} {current}/{CONTROLLER} --print-controller-sha256" in out
    assert not Path(os.environ["HERMES_HOME"]).exists()

    inodes = {path.name: path.stat().st_ino for path in release.iterdir()}
    assert installer.main(args) == 0
    assert {path.name: path.stat().st_ino for path in release.iterdir()} == inodes
    assert os.readlink(current) == f"releases/{reviewed[:12]}"
    capsys.readouterr()

    assert installer.main(["--verify", "--prefix", str(prefix)]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["ok"] is True
    assert report["controller_sha256"] == report["pinned_sha256"] == reviewed
    assert report["releases"] == {reviewed[:12]: reviewed}
    assert report["release"] == str(release)


def test_failed_release_probe_preserves_previous_pointer(
    installer, package, gateway_python, tmp_path, harness, real_subprocess, monkeypatch
):
    prefix = tmp_path / "prefix"
    previous = prefix / "releases" / "previous"
    previous.mkdir(parents=True)
    current = prefix / "current"
    current.symlink_to("releases/previous")
    run = installer._run_interpreter

    def fail_release_probe(command, cwd):
        if Path(command[1]).is_relative_to(prefix):
            raise installer.InstallBlocked("release probe refused")
        return run(command, cwd)

    monkeypatch.setattr(installer, "_run_interpreter", fail_release_probe)
    reviewed = harness.source_pin["extracted_sha256"]
    assert installer.main(install_args(package, gateway_python.path, prefix, reviewed)) == 2
    assert current.resolve() == previous


def test_switch_keeps_the_release_an_in_flight_transaction_was_sealed_for(
    installer, gateway_python, tmp_path, harness, real_subprocess
):
    prefix = tmp_path / "prefix"
    first = stage(tmp_path, "first")
    first_digest = harness.source_pin["extracted_sha256"]
    later = stage(tmp_path, "later")
    (later / CONTROLLER).write_bytes((later / CONTROLLER).read_bytes() + b"\n")
    later_digest = digest_of(later / CONTROLLER)
    pin = json.loads((later / "SOURCE.json").read_text(encoding="utf-8"))
    pin["extracted_sha256"] = later_digest
    (later / "SOURCE.json").write_text(json.dumps(pin), encoding="utf-8")

    assert installer.main(install_args(first, gateway_python.path, prefix, first_digest)) == 0
    assert installer.main(install_args(later, gateway_python.path, prefix, later_digest)) == 0

    assert os.readlink(prefix / "current") == f"releases/{later_digest[:12]}"
    retained = prefix / "releases" / first_digest[:12] / CONTROLLER
    assert digest_of(retained) == first_digest
    assert digest_of(prefix / "releases" / later_digest[:12] / CONTROLLER) == later_digest

    assert installer.main(install_args(first, gateway_python.path, prefix, first_digest)) == 0

    assert os.readlink(prefix / "current") == f"releases/{first_digest[:12]}"
    assert digest_of(prefix / "releases" / later_digest[:12] / CONTROLLER) == later_digest
    assert sorted(path.name for path in (prefix / "releases").iterdir()) == sorted(
        [first_digest[:12], later_digest[:12]]
    )


def test_reviewed_digest_must_be_the_package_digest(installer, package, harness):
    with pytest.raises(installer.InstallBlocked, match="reviewed controller digest differs"):
        installer.load_package(package, reviewed_sha256="0" * 64)
    with pytest.raises(installer.InstallBlocked, match="must be a lowercase SHA-256"):
        installer.load_package(package, reviewed_sha256="reviewed")


def test_package_bytes_must_match_the_pin(installer, package, harness):
    (package / CONTROLLER).write_bytes((package / CONTROLLER).read_bytes() + b"\n")
    with pytest.raises(installer.InstallBlocked, match="differs from SOURCE.json extracted_sha256"):
        installer.load_package(package, reviewed_sha256=harness.source_pin["extracted_sha256"])


def test_package_controller_must_be_a_regular_file(installer, package, harness):
    (package / CONTROLLER).unlink()
    with pytest.raises(installer.InstallBlocked, match="cannot read hermes_bounded_restart.py"):
        installer.load_package(package, reviewed_sha256=harness.source_pin["extracted_sha256"])
    (package / CONTROLLER).symlink_to(Path(__file__))
    with pytest.raises(installer.InstallBlocked, match="must be a regular file"):
        installer.load_package(package, reviewed_sha256=harness.source_pin["extracted_sha256"])


@pytest.mark.parametrize(
    "mutate, message",
    [
        (lambda raw: raw.update(controller_version=9), "CONTROLLER_VERSION differs"),
        (lambda raw: raw.update(entry_point="../hermes_bounded_restart.py"), "entry_point must be a file name"),
        (lambda raw: raw.update(host_contracts=[]), "host_contracts must name a module and its symbols"),
        (lambda raw: raw["host_contracts"][0].update(symbols=[]), "host_contracts must name a module and its symbols"),
    ],
    ids=["version", "entry-point", "no-contracts", "no-symbols"],
)
def test_source_json_must_describe_the_bytes_beside_it(installer, package, harness, mutate, message):
    source = json.loads((package / "SOURCE.json").read_text(encoding="utf-8"))
    mutate(source)
    (package / "SOURCE.json").write_text(json.dumps(source), encoding="utf-8")
    with pytest.raises(installer.InstallBlocked, match=message):
        installer.load_package(package, reviewed_sha256=harness.source_pin["extracted_sha256"])


def test_interpreter_must_import_every_borrowed_contract(
    installer, package, gateway_python, tmp_path, harness, real_subprocess, capsys, monkeypatch
):
    # The runner's working directory is a Hermes checkout carrying a real gateway package;
    # the probe must resolve the contracts from the interpreter, never from the cwd.
    checkout = Path(__file__).resolve().parents[3] / "hermes-agent"
    if (checkout / "gateway" / "__init__.py").is_file():
        monkeypatch.chdir(checkout)
    (gateway_python.contracts / "control_socket.py").write_text("answer = None\n", encoding="utf-8")
    prefix = tmp_path / "prefix"

    assert installer.main([*install_args(package, gateway_python.path, prefix, harness.source_pin["extracted_sha256"]), "--check"]) == 2

    err = capsys.readouterr().err
    assert "cannot import the gateway contracts" in err
    assert err.strip().endswith("gateway.control_socket.query_gateway_control")
    assert not prefix.exists()


def test_interpreter_must_print_the_package_digest(
    installer, package, gateway_python, tmp_path, harness, monkeypatch, capsys
):
    monkeypatch.setattr(installer, "_run_interpreter", lambda command, cwd: harness.completed(0, stdout="0" * 64))
    prefix = tmp_path / "prefix"

    assert installer.main([*install_args(package, gateway_python.path, prefix, harness.source_pin["extracted_sha256"]), "--check"]) == 2

    assert "did not print the package digest" in capsys.readouterr().err
    assert not prefix.exists()


def test_probe_failure_names_the_interpreter(
    installer, package, gateway_python, tmp_path, harness, monkeypatch, capsys
):
    seen = []

    def timed_out(command, cwd):
        seen.append((command, cwd))
        raise installer.subprocess.TimeoutExpired(command, 120)

    monkeypatch.setattr(installer, "_run_interpreter", timed_out)
    prefix = tmp_path / "prefix"

    assert installer.main([*install_args(package, gateway_python.path, prefix, harness.source_pin["extracted_sha256"]), "--check"]) == 2

    assert "interpreter probe timed out" in capsys.readouterr().err
    assert seen == [([str(gateway_python.path), str(package / CONTROLLER), "--print-controller-sha256"], package)]


@pytest.mark.parametrize("python, message", [("python3", "must be an absolute path"), ("/nonexistent/python", "not an executable file")])
def test_interpreter_must_be_an_absolute_executable_path(
    installer, package, gateway_python, tmp_path, harness, python, message
):
    prefix = tmp_path / "prefix"
    with pytest.raises(installer.InstallBlocked, match=message):
        installer.preflight(installer.load_package(package, reviewed_sha256=harness.source_pin["extracted_sha256"]), Path(python), prefix)


def test_installer_refuses_root(
    installer, package, gateway_python, tmp_path, harness, monkeypatch, capsys
):
    monkeypatch.setattr(installer.os, "geteuid", lambda: 0)
    prefix = tmp_path / "prefix"

    assert installer.main([*install_args(package, gateway_python.path, prefix, harness.source_pin["extracted_sha256"]), "--check"]) == 2

    assert "run as the gateway's user, not root" in capsys.readouterr().err
    assert not prefix.exists()


def test_prefix_must_be_absolute_unlinked_and_outside_the_hermes_home(
    installer, package, gateway_python, tmp_path, harness, real_subprocess, capsys
):
    reviewed = harness.source_pin["extracted_sha256"]
    (tmp_path / "elsewhere").mkdir()
    (tmp_path / "linked").symlink_to(tmp_path / "elsewhere", target_is_directory=True)
    inside = Path(os.environ["HERMES_HOME"]) / "libexec"
    cases = [
        ("relative/prefix", "must be an absolute path"),
        (tmp_path / "linked", "must not be a symbolic link"),
        (inside, "must not live inside the Hermes home"),
    ]
    for prefix, message in cases:
        assert installer.main([*install_args(package, gateway_python.path, Path(prefix), reviewed), "--check"]) == 2, prefix
        assert message in capsys.readouterr().err
    assert not (tmp_path / "elsewhere" / "releases").exists()
    assert not inside.exists()


def test_current_is_never_replaced_when_it_is_not_a_symlink(
    installer, package, gateway_python, tmp_path, harness, real_subprocess, capsys
):
    prefix = tmp_path / "prefix"
    prefix.mkdir()
    (prefix / "current").write_text("operator file\n", encoding="utf-8")

    assert installer.main(install_args(package, gateway_python.path, prefix, harness.source_pin["extracted_sha256"])) == 2

    assert "exists and is not a symbolic link" in capsys.readouterr().err
    assert (prefix / "current").read_text(encoding="utf-8") == "operator file\n"
    assert [path.name for path in prefix.iterdir()] == ["current"]


def test_a_differing_installed_release_is_never_overwritten(
    installer, package, gateway_python, tmp_path, harness, real_subprocess, capsys
):
    prefix = tmp_path / "prefix"
    reviewed = harness.source_pin["extracted_sha256"]
    tampered = prefix / "releases" / reviewed[:12] / CONTROLLER
    tampered.parent.mkdir(parents=True)
    tampered.write_text("print('tampered')\n", encoding="utf-8")

    assert installer.main(install_args(package, gateway_python.path, prefix, reviewed)) == 2

    assert "refusing to overwrite" in capsys.readouterr().err
    assert tampered.read_text(encoding="utf-8") == "print('tampered')\n"
    assert [path.name for path in tampered.parent.iterdir()] == [CONTROLLER]
    assert not (prefix / "current").exists()
    assert not [path for path in (prefix / "releases").iterdir() if path.name.startswith(".staging-")]


def test_verify_flags_a_tampered_install(
    installer, package, gateway_python, tmp_path, harness, real_subprocess, capsys
):
    prefix = tmp_path / "prefix"
    reviewed = harness.source_pin["extracted_sha256"]
    assert installer.main(install_args(package, gateway_python.path, prefix, reviewed)) == 0
    capsys.readouterr()
    (prefix / "current" / CONTROLLER).write_text("print('tampered')\n", encoding="utf-8")

    assert installer.main(["--verify", "--prefix", str(prefix)]) == 2

    report = json.loads(capsys.readouterr().out)
    assert report["ok"] is False
    assert report["pinned_sha256"] == reviewed
    assert report["controller_sha256"] == digest_of(prefix / "current" / CONTROLLER) != reviewed


def test_verify_blocks_on_an_uninstalled_or_foreign_pointer(installer, tmp_path, capsys):
    prefix = tmp_path / "prefix"
    assert installer.main(["--verify", "--prefix", str(prefix)]) == 2
    assert "nothing is installed" in capsys.readouterr().err
    prefix.mkdir()
    (prefix / "releases").mkdir()
    (tmp_path / "outside").mkdir()
    (prefix / "current").symlink_to(tmp_path / "outside", target_is_directory=True)
    assert installer.main(["--verify", "--prefix", str(prefix)]) == 2
    assert "points outside" in capsys.readouterr().err


def test_cli_requires_the_reviewed_digest_and_interpreter(installer, tmp_path, capsys):
    with pytest.raises(SystemExit) as stopped:
        installer.main(["--prefix", str(tmp_path / "prefix")])
    assert stopped.value.code == 2
    assert "--controller-sha256 and --python are required" in capsys.readouterr().err
