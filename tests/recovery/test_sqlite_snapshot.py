from contextlib import closing
import importlib.util
import json
from pathlib import Path
import sqlite3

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
        if p == wal:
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
