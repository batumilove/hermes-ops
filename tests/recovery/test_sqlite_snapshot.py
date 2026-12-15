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
