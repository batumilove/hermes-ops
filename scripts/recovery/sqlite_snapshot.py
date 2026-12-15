"""Private, uncapped online SQLite backups for explicit pre-update store lists.

No service, update, retention or production restore operations. Each database
has its own consistent read point. A manifest is published only after a full
offline restore rehearsal and quick_check of every database, regardless of size.
"""
import argparse
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
import tempfile
import time


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def member(root, name):
    path = root / name
    if (Path(name).is_absolute() or ".." in Path(name).parts or
            path.resolve(strict=True) != path or not path.is_file()):
        raise ValueError(f"Unsafe or missing store: {name}")
    return path


def copy_store(source, target, seconds):
    end = time.monotonic() + seconds

    def progress(status, remaining, total):
        if time.monotonic() >= end:
            raise TimeoutError(f"Snapshot deadline exceeded for {source.name}")

    target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.close(os.open(target, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
    with closing(sqlite3.connect(source.as_uri() + "?mode=ro", uri=True, timeout=2)) as src:
        wal = src.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        if wal:
            # Pin one WAL snapshot so active writers cannot restart a large backup.
            # Rollback journals instead release the reader between backup steps.
            src.execute("BEGIN")
            src.execute("SELECT count(*) FROM sqlite_schema").fetchone()
        with closing(sqlite3.connect(target)) as dst:
            src.backup(dst, pages=1024, progress=progress, sleep=0.1)
            if dst.execute("PRAGMA journal_mode=DELETE").fetchone()[0] != "delete":
                raise RuntimeError("Snapshot still requires a journal")
    with target.open("rb") as stream:
        os.fsync(stream.fileno())


def rehearse(root, records):
    with tempfile.TemporaryDirectory(dir=root) as scratch:
        for record in records:
            source = member(root / "stores", record["path"])
            if source.stat().st_size != record["bytes"]:
                raise ValueError("Snapshot size changed")
            copy = Path(scratch) / "restored.db"
            shutil.copyfile(source, copy)
            if digest(copy) != record["sha256"]:
                raise ValueError("Snapshot checksum mismatch")
            with closing(sqlite3.connect(copy.as_uri() + "?immutable=1&mode=ro", uri=True)) as db:
                if db.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
                    raise ValueError(f"Failed integrity check: {record['path']}")
                if not db.execute("SELECT 1 FROM sqlite_schema WHERE type='table' LIMIT 1").fetchone():
                    raise ValueError(f"Empty database: {record['path']}")
            copy.unlink()


def estimated_bytes(source):
    # A final connection can checkpoint and unlink the WAL at any time.
    # Sample the main file last so it includes pages from a vanished WAL.
    try:
        wal = source.with_name(source.name + "-wal").stat().st_size
    except FileNotFoundError:
        wal = 0
    return source.stat().st_size + wal


def sync_directory(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def snapshot(home, destination, names, seconds=900):
    home = home.resolve(strict=True)
    if destination.is_symlink():
        raise ValueError("Destination must be a new directory")
    root = destination.resolve()
    paths = [member(home, name) for name in names]
    if not paths or len(set(paths)) != len(paths) or root.is_relative_to(home):
        raise ValueError("Specify distinct source stores and a new directory outside the home")
    sizes = [estimated_bytes(p) for p in paths]
    if shutil.disk_usage(root.parent).free < sum(sizes) + max(sizes) + (64 << 20):
        raise OSError("Insufficient space for snapshots and isolated restore")
    root.mkdir(mode=0o700)
    directories = {root, root.parent}
    records = []
    for source in paths:
        name = str(source.relative_to(home))
        target = root / "stores" / name
        started = time.time()
        copy_store(source, target, seconds)
        for directory in target.parents:
            if directory in directories:
                break
            directories.add(directory)
        records.append(dict(path=name, bytes=target.stat().st_size, sha256=digest(target),
                            started=started, finished=time.time()))
        print(f"Copied {name} ({target.stat().st_size} bytes)", flush=True)
    rehearse(root, records)
    pending = root / "manifest.partial"
    with pending.open("x") as stream:
        json.dump(dict(schema=1, verified=time.time(), stores=records), stream, indent=2)
        stream.flush()
        os.fsync(stream.fileno())
    # Persist the entire store hierarchy before exposing the manifest.
    for directory in sorted(directories, key=lambda p: len(p.parts), reverse=True):
        sync_directory(directory)
    pending.rename(root / "manifest.json")
    sync_directory(root)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("home", type=Path)
    parser.add_argument("destination", type=Path)
    parser.add_argument("stores", nargs="+")
    args = parser.parse_args()
    snapshot(args.home, args.destination, args.stores)
