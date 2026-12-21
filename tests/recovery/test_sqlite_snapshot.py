from contextlib import closing
import importlib.util
import json
from pathlib import Path
import sqlite3
import subprocess
import sys

import pytest

spec = importlib.util.spec_from_file_location(
    "sqlite_snapshot", Path(__file__).resolve().parents[2] / "scripts/recovery/sqlite_snapshot.py")
snapshot = importlib.util.module_from_spec(spec)
spec.loader.exec_module(snapshot)


def test_live_wal_and_profile_are_independently_restorable(tmp_path):
    home, out = tmp_path / "home", tmp_path / "backup"
    profile = home / "profiles/shop"
    profile.mkdir(parents=True)
    with closing(sqlite3.connect(home / "state.db")) as live:
        live.execute("PRAGMA journal_mode=WAL")
        live.execute("CREATE TABLE messages(body BLOB)")
        live.execute("INSERT INTO messages VALUES(zeroblob(5000000))")
        live.commit()
        with closing(sqlite3.connect(profile / "state.db")) as other:
            other.execute("CREATE TABLE other(id INTEGER)")
        live.execute("INSERT INTO messages VALUES('uncommitted')")
        snapshot.snapshot(home, out, ["state.db", "profiles/shop/state.db"])
        assert live.in_transaction
    records = json.loads((out / "manifest.json").read_text())["stores"]
    assert len(records) == 2
    db = out / "stores/state.db"
    assert db.stat().st_mode & 0o077 == 0
    with closing(sqlite3.connect(db)) as restored:
        assert restored.execute("SELECT length(body) FROM messages").fetchall() == [(5000000,)]
        restored.execute("DELETE FROM messages")
        restored.commit()
    with pytest.raises(ValueError, match="checksum"):
        snapshot.rehearse(out, records)


def test_failure_cannot_publish_or_overwrite(tmp_path):
    home, out = tmp_path / "home", tmp_path / "backup"
    home.mkdir()
    db = home / "state.db"
    with closing(sqlite3.connect(db)) as src:
        src.execute("CREATE TABLE example(id INTEGER)")
    with pytest.raises(TimeoutError):
        snapshot.snapshot(home, out, ["state.db"], seconds=0)
    assert not (out / "manifest.json").exists()
    with pytest.raises(FileExistsError):
        snapshot.snapshot(home, out, ["state.db"])
    (home / "link.db").symlink_to(db)
    with pytest.raises(ValueError):
        snapshot.snapshot(home, tmp_path / "second", ["link.db"])


def test_trusted_alias_and_parent_components(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    with closing(sqlite3.connect(home / "state.db")) as src:
        src.execute("CREATE TABLE example(id INTEGER)")
    alias = tmp_path / "alias"
    alias.symlink_to(tmp_path, target_is_directory=True)
    snapshot.snapshot(home, alias / "home" / ".." / "backup", ["state.db"])
    assert (tmp_path / "backup/manifest.json").is_file()
    with pytest.raises(ValueError):
        snapshot.snapshot(home, alias / "home" / "backup", ["state.db"])


def test_checkpoint_during_estimate(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    path = home / "state.db"
    src = sqlite3.connect(path)
    src.execute("PRAGMA journal_mode=WAL")
    src.execute("CREATE TABLE example(id INTEGER)")
    wal = home / "state.db-wal"
    original = Path.stat
    removed = False

    def checkpoint(p, *args, **kwargs):
        nonlocal removed
        result = original(p, *args, **kwargs)
        if p == wal and not removed and kwargs.get("follow_symlinks", True):
            src.close()  # final connection checkpoints the WAL and removes it
            with pytest.raises(FileNotFoundError):
                original(wal)
            removed = True
        return result

    monkeypatch.setattr(Path, "stat", checkpoint)
    try:
        snapshot.snapshot(home, tmp_path / "backup", ["state.db"])
        assert removed
        assert (tmp_path / "backup/manifest.json").is_file()
    finally:
        src.close()


def test_directory_durability_before_and_after_publication(tmp_path, monkeypatch):
    import os
    import stat

    home, out = tmp_path / "home", tmp_path / "backup"
    (home / "profile").mkdir(parents=True)
    with closing(sqlite3.connect(home / "profile/state.db")) as src:
        src.execute("CREATE TABLE example(id INTEGER)")
    original = os.fsync
    synced = []

    def trace(fd):
        info = os.fstat(fd)
        if stat.S_ISDIR(info.st_mode):
            synced.append((info.st_ino, (out / "manifest.json").exists()))
        original(fd)

    monkeypatch.setattr(os, "fsync", trace)
    snapshot.snapshot(home, out, ["profile/state.db"])
    for directory in (out / "stores/profile", out / "stores", out, tmp_path):
        assert (directory.stat().st_ino, False) in synced
    assert (out.stat().st_ino, True) in synced


SERVED = ["cron/executions.db", "kanban/boards/main/kanban.db", "plugins/honcho/cache.db",
          "profiles/shop/kanban/boards/work/kanban.db", "profiles/shop/state.db", "state.db"]
ARCHIVED = ["profiles/.deleted/1700000000/old/state.db", "state-snapshots/2026/state.db",
            "backups/pre-update-1/state.db", "skills/s/node_modules/pkg/x.db"]


def make_home(tmp_path):
    home = tmp_path / "home"
    for name in SERVED + ARCHIVED:
        path = home / name
        path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(path)) as db:
            db.execute("CREATE TABLE example(id INTEGER)")
    (home / "notes.db").write_text("not a database")
    (home / "empty.db").touch()
    return home


def test_inventory_lists_every_served_store_and_refuses_symlinks(tmp_path):
    home = make_home(tmp_path)
    with closing(sqlite3.connect(home / "state.db")) as big:
        big.execute("CREATE TABLE blob(body BLOB)")
        big.execute("INSERT INTO blob VALUES(zeroblob(1 << 20))")
        big.commit()
    live = sqlite3.connect(home / "lcm.db")
    try:
        live.execute("PRAGMA journal_mode=WAL")
        live.execute("CREATE TABLE open(id INTEGER)")
        live.commit()
        found = snapshot.discover(home, oversized=1 << 20)
    finally:
        live.close()
    assert [record["path"] for record in found] == sorted(SERVED + ["lcm.db"])
    assert [record["path"] for record in found if record["oversized"]] == ["state.db"]
    assert set(found[[r["path"] for r in found].index("lcm.db")]["sidecars"]) == {"-wal", "-shm"}
    assert found[0]["sidecars"] == []
    (home / "alias.db").symlink_to(home / "state.db")
    with pytest.raises(ValueError, match="symlink"):
        snapshot.discover(home)
    (home / "alias.db").unlink()
    (home / "skills/link").symlink_to(home / "profiles/shop", target_is_directory=True)
    assert [record["path"] for record in snapshot.discover(home)] == sorted(SERVED + ["lcm.db"])
    (home / "profiles/shop2").symlink_to(home / "profiles/shop", target_is_directory=True)
    with pytest.raises(ValueError, match="symlink"):
        snapshot.discover(home)


def test_snapshot_refuses_incomplete_coverage_before_creating_anything(tmp_path):
    home = make_home(tmp_path)
    out = tmp_path / "backup"
    with pytest.raises(ValueError, match="Incomplete coverage.*kanban/boards/main/kanban.db"):
        snapshot.snapshot(home, out, ["state.db"])
    assert not out.exists()
    with pytest.raises(ValueError, match="Exclusions name no discovered store"):
        snapshot.snapshot(home, out, SERVED, exclude=["kanban.db"])
    assert not out.exists()
    snapshot.snapshot(home, out, SERVED, exclude=["plugins/honcho/cache.db"])
    manifest = json.loads((out / "manifest.json").read_text())
    assert manifest["schema"] == 2
    assert manifest["inventory"] == sorted(SERVED)
    assert manifest["excluded"] == ["plugins/honcho/cache.db"]
    assert [record["path"] for record in manifest["stores"]] == [p for p in SERVED if p != "plugins/honcho/cache.db"]
    assert not (out / "stores/plugins").exists()
    snapshot.snapshot(home, tmp_path / "all", None)
    everything = json.loads((tmp_path / "all/manifest.json").read_text())
    assert [record["path"] for record in everything["stores"]] == sorted(SERVED)
    assert everything["excluded"] == []
    with pytest.raises(ValueError, match="outside the home"):
        snapshot.snapshot(home, home / "nested", None)
    assert not (home / "nested").exists()


def test_verify_rechecks_coverage_and_every_digest(tmp_path):
    home = make_home(tmp_path)
    out = tmp_path / "backup"
    snapshot.snapshot(home, out, None, exclude=["plugins/honcho/cache.db"])
    assert snapshot.verify(home, out) == []
    (tmp_path / "partial").mkdir()
    (tmp_path / "partial/manifest.partial").write_text("{}")
    with pytest.raises(ValueError, match="incomplete"):
        snapshot.verify(home, tmp_path / "partial")
    fresh = home / "profiles/new/state.db"
    fresh.parent.mkdir()
    with closing(sqlite3.connect(fresh)) as db:
        db.execute("CREATE TABLE example(id INTEGER)")
    with pytest.raises(ValueError, match="Incomplete coverage.*profiles/new/state.db"):
        snapshot.verify(home, out)
    fresh.unlink()
    fresh.parent.rmdir()
    with (out / "stores/state.db").open("r+b") as stream:
        stream.seek(0)
        stream.write(b"\x00")
    with pytest.raises(ValueError, match="checksum mismatch: state.db"):
        snapshot.verify(home, out)
    whole = tmp_path / "whole"
    snapshot.snapshot(home, whole, None)
    (home / "kanban/boards/main/kanban.db").unlink()
    (home / "kanban/boards/main").rmdir()
    assert snapshot.verify(home, whole) == ["kanban/boards/main/kanban.db"]


def test_cli_inventory_snapshot_and_verify_exit_codes(tmp_path):
    home = make_home(tmp_path)
    script = Path(snapshot.__file__)

    def run(*args):
        return subprocess.run([sys.executable, script, *map(str, args)], capture_output=True, text=True)

    listed = run(home, "--inventory", "--json")
    assert listed.returncode == 0, listed.stderr
    assert [record["path"] for record in json.loads(listed.stdout)] == sorted(SERVED)
    text = run(home, "--inventory")
    assert text.returncode == 0 and "6 stores" in text.stdout and "profiles/shop/state.db" in text.stdout
    assert run(home, tmp_path / "backup", "--all").returncode == 0
    verified = run(home, tmp_path / "backup", "--verify")
    assert verified.returncode == 0, verified.stderr
    partial = run(home, tmp_path / "partial", "state.db")
    assert partial.returncode == 1 and "Incomplete coverage" in partial.stderr
    assert not (tmp_path / "partial").exists()
    assert run(home, tmp_path / "cli", "state.db", "cron/executions.db", "kanban/boards/main/kanban.db",
               "plugins/honcho/cache.db", "profiles/shop/kanban/boards/work/kanban.db",
               "profiles/shop/state.db").returncode == 0
    (home / "alias.db").symlink_to(home / "state.db")
    refused = run(home, tmp_path / "second", "--all")
    assert refused.returncode == 1 and "symlink" in refused.stderr
    assert not (tmp_path / "second").exists()
    assert run(home, "--inventory").returncode == 1
    assert run(home, tmp_path / "missing", "--verify").returncode == 1
    assert run(home, tmp_path / "backup", "state.db", "--all").returncode == 2
    assert run(tmp_path / "nowhere", "--inventory").returncode == 1


def test_managed_locations_and_sidecars(tmp_path):
    home = make_home(tmp_path)
    extra = ["profiles/shop/state/tracker/data.sqlite3", "insights/summary.sqlite"]
    for name in extra + ["state/archive/evidence/copy.db", "cache/documents/cache.db"]:
        path = home / name
        path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(path)) as db:
            db.execute("CREATE TABLE sample(i)")
    (home / "plugins/linked").symlink_to(home / "cache", target_is_directory=True)
    assert [r["path"] for r in snapshot.discover(home)] == sorted(SERVED + extra)
    (home / "state.db-wal").symlink_to(home / "missing")
    with pytest.raises(ValueError, match="sidecar"):
        snapshot.discover(home)


def test_new_store_during_rehearsal_blocks_publication(tmp_path, monkeypatch):
    home = make_home(tmp_path)
    out = tmp_path / "backup"
    original = snapshot.rehearse

    def add_store(root, records):
        original(root, records)
        with closing(sqlite3.connect(home / "new.db")) as db:
            db.execute("CREATE TABLE sample(i)")

    monkeypatch.setattr(snapshot, "rehearse", add_store)
    with pytest.raises(ValueError, match="Incomplete coverage"):
        snapshot.snapshot(home, out, None)
    assert not (out / "manifest.json").exists()


def replace_summary(home, value):
    replacement = home / "insights/next"
    replacement.parent.mkdir(exist_ok=True)
    with closing(sqlite3.connect(replacement)) as db:
        db.execute("CREATE TABLE summary(total INTEGER)")
        db.execute("INSERT INTO summary VALUES (?)", (value,))
        db.commit()
    replacement.replace(home / "insights/summary.db")


def test_copy_last_rehearses_the_new_generation_after_slow_stores(tmp_path, monkeypatch):
    home, out = make_home(tmp_path), tmp_path / "backup"
    name = "insights/summary.db"
    replace_summary(home, 1)
    rehearse = snapshot.rehearse
    checked = []

    def rotate(root, records):
        rehearse(root, records)
        checked.append([row["path"] for row in records])
        if len(checked) == 1:
            replace_summary(home, 2)

    monkeypatch.setattr(snapshot, "rehearse", rotate)
    assert snapshot.main([str(home), str(out), "--all", "--copy-last", "./" + name]) == 0
    assert checked == [sorted(SERVED), [name]]
    assert snapshot.verify(home, out) == []
    manifest = json.loads((out / "manifest.json").read_text())
    assert manifest["excluded"] == [] and manifest["copy_last"] == [name]
    assert {row["path"] for row in manifest["stores"]} == {*SERVED, name}
    with closing(sqlite3.connect(out / "stores" / name)) as db:
        assert db.execute("SELECT total FROM summary").fetchall() == [(2,)]
    replace_summary(home, 3)
    with pytest.raises(ValueError, match="Store replaced"):
        snapshot.verify(home, out)


def test_copy_last_binds_identity_before_opening_the_database(tmp_path, monkeypatch):
    home, out = make_home(tmp_path), tmp_path / "backup"
    name = "insights/summary.db"
    replace_summary(home, 1)
    copy = snapshot.copy_store

    def rotate(source, target, seconds):
        if source == home / name:
            replace_summary(home, 2)
        copy(source, target, seconds)

    monkeypatch.setattr(snapshot, "copy_store", rotate)
    with pytest.raises(ValueError, match="Store replaced"):
        snapshot.snapshot(home, out, None, copy_last=[name])
    assert not (out / "manifest.json").exists()


def test_verify_accepts_older_manifests_but_refuses_uncovered_copy_last(tmp_path):
    home, out = make_home(tmp_path), tmp_path / "backup"
    snapshot.snapshot(home, out, None, exclude=["state.db"])
    manifest = out / "manifest.json"
    data = json.loads(manifest.read_text())
    data.pop("copy_last", None)
    manifest.write_text(json.dumps(data))
    assert snapshot.verify(home, out) == []
    for invalid in (["state.db"], ["absent.db"], [None], "cron/executions.db"):
        manifest.write_text(json.dumps(dict(data, copy_last=invalid)))
        with pytest.raises(ValueError, match="Invalid inventory"):
            snapshot.verify(home, out)


@pytest.mark.parametrize("copy_last", [(), ("insights/summary.db",)])
def test_replacement_after_its_own_copy_blocks_publication(tmp_path, monkeypatch, copy_last):
    home, out = make_home(tmp_path), tmp_path / "backup"
    name = "insights/summary.db"
    replace_summary(home, 1)
    rehearse = snapshot.rehearse

    def rotate(root, records):
        rehearse(root, records)
        if any(row["path"] == name for row in records):
            replace_summary(home, 2)

    monkeypatch.setattr(snapshot, "rehearse", rotate)
    with pytest.raises(ValueError, match="Store replaced"):
        snapshot.snapshot(home, out, None, copy_last=copy_last)
    assert not (out / "manifest.json").exists()


def test_copy_last_must_be_an_included_store(tmp_path):
    home, out = make_home(tmp_path), tmp_path / "backup"
    for name in ("state.db", "unknown.db", "../state.db"):
        with pytest.raises(ValueError, match="copy last"):
            snapshot.snapshot(home, out, None, exclude=["state.db"], copy_last=[name])
        assert not out.exists()
    for args in ([str(home), "--inventory"], [str(home), str(out), "--verify"]):
        with pytest.raises(SystemExit) as error:
            snapshot.main([*args, "--copy-last", "state.db"])
        assert error.value.code == 2


def test_invalid_manifest_and_explicit_extra_store(tmp_path):
    home = make_home(tmp_path)
    out = tmp_path / "backup"
    snapshot.snapshot(home, out, SERVED + [ARCHIVED[0]])
    assert snapshot.verify(home, out) == []
    manifest = out / "manifest.json"
    data = json.loads(manifest.read_text())
    data["excluded"] = ["state.db"]
    manifest.write_text(json.dumps(data))
    with pytest.raises(ValueError, match="Invalid inventory"):
        snapshot.verify(home, out)


def test_retired_exclusion_during_rehearsal(tmp_path, monkeypatch):
    home = make_home(tmp_path)
    out = tmp_path / "backup"
    excluded = "plugins/honcho/cache.db"
    original = snapshot.rehearse

    def retire(root, records):
        original(root, records)
        (home / excluded).unlink()

    monkeypatch.setattr(snapshot, "rehearse", retire)
    snapshot.snapshot(home, out, None, exclude=[excluded])
    assert snapshot.verify(home, out) == [excluded]


@pytest.mark.parametrize("exclude", [[], ["state.db"]])
def test_replacement_cannot_inherit_coverage(tmp_path, exclude):
    home = make_home(tmp_path)
    out = tmp_path / "backup"
    snapshot.snapshot(home, out, None, exclude=exclude)
    with closing(sqlite3.connect(home / "state.db")) as db:
        db.execute("CREATE TABLE change(i)")
    assert snapshot.verify(home, out) == []
    with closing(sqlite3.connect(tmp_path / "replacement")) as db:
        db.execute("CREATE TABLE sample(i)")
    (tmp_path / "replacement").replace(home / "state.db")
    with pytest.raises(ValueError, match="Store replaced"):
        snapshot.verify(home, out)


def test_historical_integrity_is_independent_of_live_coverage(tmp_path):
    home = make_home(tmp_path)
    out = tmp_path / "backup"
    snapshot.snapshot(home, out, None)
    manifest = out / "manifest.json"
    stores = json.loads(manifest.read_text())["stores"]
    manifest.write_text(json.dumps(dict(schema=1, stores=stores[:1])))
    with pytest.raises(ValueError, match="No store identities"):
        snapshot.verify(home, out)
    assert snapshot.verify(tmp_path / "gone", out, integrity_only=True) == []
    (out / "stores" / stores[0]["path"]).write_bytes(b"bad")
    with pytest.raises(ValueError, match="checksum"):
        snapshot.verify(home, out, integrity_only=True)
