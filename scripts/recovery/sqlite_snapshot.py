"""Private, uncapped online SQLite backups for explicit pre-update store lists.

No service, update, retention or production restore operations. Each database
has its own consistent read point. A manifest is published only after a full
offline restore rehearsal and quick_check of every database, regardless of size.

The routine is inventory, snapshot, verify. ``--inventory`` lists SQLite files in standard
Hermes state locations, including profile homes and Kanban boards. A snapshot refuses to start while a discovered store is
neither listed nor explicitly excluded, and ``--verify`` re-proves a published
manifest against a fresh inventory.
"""
import argparse
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
import sys
import tempfile
import time

DEFAULT_OVERSIZED = 100 << 20
SIDECARS = ("-wal", "-shm", "-journal")
SQLITE_HEADER = b"SQLite format 3\x00"
# Archived copies and dependencies under the home are never served stores.
PRUNED_DIRS = {"node_modules", "__pycache__", "logs", "backups", "state-snapshots"}
STATE_DIRS = {"cron", "gateway", "insights", "kanban", "plugins", "state"}


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def member(root, name):
    path = root / name
    if (Path(name).is_absolute() or ".." in Path(name).parts or
            path.resolve(strict=True) != path or not path.is_file()):
        raise ValueError(f"Unsafe or missing store: {name}")
    return path


def sidecar_path(path, suffix):
    return path.with_name(path.name + suffix)


def is_store(path):
    # A fresh WAL-mode database can be empty in its main file with everything in the WAL.
    if path.is_symlink():
        raise ValueError(f"Unsafe store reached through a symlink: {path}")
    if not path.is_file():
        raise ValueError(f"Unsafe store type: {path}")
    if any(sidecar_path(path, s).is_symlink() for s in SIDECARS):
        raise ValueError(f"Unsafe symlink sidecar: {path}")
    with path.open("rb") as stream:
        head = stream.read(16)
    return head == SQLITE_HEADER or (not head and any(sidecar_path(path, s).exists() for s in SIDECARS))


def _rethrow(error):
    raise error


def discover(home, oversized=DEFAULT_OVERSIZED):
    """Search state locations without walking unrelated worktrees and archives."""
    found = []
    for directory, subdirs, files in os.walk(home, onerror=_rethrow):
        here = Path(directory)
        parts = here.relative_to(home).parts
        relative = parts[2:] if parts[:1] == ("profiles",) else parts
        kept = []
        for name in subdirs:
            if name.startswith("."):
                continue
            if relative[:1] == ("state",) and len(relative) >= 2:
                continue
            if not parts:
                if name != "profiles" and name not in STATE_DIRS:
                    continue
            elif parts[0] == "profiles" and len(parts) == 2:
                if name not in STATE_DIRS:
                    continue
            elif parts != ("profiles",) and name in PRUNED_DIRS:
                continue
            candidate = here / name
            if candidate.is_symlink():
                # Linked plugin packages are code outside the managed state tree.
                if relative == ("plugins",):
                    continue
                raise ValueError(f"Unsafe store directory reached through a symlink: {candidate}")
            kept.append(name)
        subdirs[:] = sorted(kept)
        for name in sorted(files):
            if not name.lower().endswith((".db", ".sqlite", ".sqlite3")):
                continue
            path = here / name
            if not is_store(path):
                continue
            size = estimated_bytes(path)
            found.append(dict(path=path.relative_to(home).as_posix(), bytes=size, oversized=size >= oversized,
                              sidecars=[s for s in SIDECARS if sidecar_path(path, s).exists()]))
    return sorted(found, key=lambda record: record["path"])


def require_coverage(known, selected, exclude):
    """Refuse stores discovered but neither snapshotted nor explicitly excluded."""
    unknown = sorted(set(exclude) - set(known))
    if unknown:
        raise ValueError(f"Exclusions name no discovered store: {unknown}")
    missing = sorted(set(known) - set(selected) - set(exclude))
    if missing:
        raise ValueError(f"Incomplete coverage, add or exclude: {missing}")


def identity(path):
    stat = path.stat()
    return [stat.st_dev, stat.st_ino, getattr(stat, "st_birthtime_ns", None)]


def check_current(home, selected, excluded, identities):
    current = {row["path"] for row in discover(home)}
    require_coverage(current, selected, current.intersection(excluded))
    gone = []
    for name in set(selected).union(excluded):
        if Path(name).is_absolute() or ".." in Path(name).parts or name not in identities:
            raise ValueError("Invalid store identity")
        path = home / name
        try:
            path.lstat()
        except FileNotFoundError:
            gone.append(name)
            continue
        if not is_store(member(home, name)) or identity(path) != identities[name]:
            raise ValueError(f"Store replaced: {name}")
    return sorted(gone)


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


def _copy_and_rehearse(home, root, names, seconds, directories):
    records = []
    for name in names:
        source = member(home, name)
        if not is_store(source):
            raise ValueError(f"Invalid SQLite source: {name}")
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
    if records:
        rehearse(root, records)
    return records


def snapshot(home, destination, names, seconds=900, *, exclude=(), oversized=DEFAULT_OVERSIZED, copy_last=()):
    """Copy ``names`` (every discovered store when ``None``) into a new ``destination``.

    Coverage is checked before anything is created, so a refused run leaves no directory."""
    home = home.resolve(strict=True)
    if destination.is_symlink():
        raise ValueError("Destination must be a new directory")
    root = destination.resolve()
    if root.is_relative_to(home):
        raise ValueError("Destination must be a new directory outside the home")
    found = discover(home, oversized)
    known = [record["path"] for record in found]
    selected = [str(Path(name)) for name in (known if names is None else names) if str(Path(name)) not in exclude]
    require_coverage(known, selected, exclude)
    late = {str(Path(name)) for name in copy_last}
    if not late.issubset(selected) or not late.issubset(known):
        raise ValueError("Stores to copy last must be discovered and included")
    paths = [member(home, name) for name in selected]
    for path in paths:
        if not is_store(path):
            raise ValueError(f"Invalid SQLite source: {path}")
    if not paths or len(set(paths)) != len(paths):
        raise ValueError("Specify distinct source stores")
    early = [name for name in selected if name not in late]
    identities = {name: identity(member(home, name)) for name in set(early).union(exclude)}
    sizes = [estimated_bytes(p) for p in paths]
    if shutil.disk_usage(root.parent).free < sum(sizes) + max(sizes) + (64 << 20):
        raise OSError("Insufficient space for snapshots and isolated restore")
    root.mkdir(mode=0o700)
    directories = {root, root.parent}
    records = _copy_and_rehearse(home, root, early, seconds, directories)
    # Generated summaries can rotate during a long rehearsal. Bind their identities
    # before copying their current bytes, never after accepting an earlier copy.
    identities.update({name: identity(member(home, name)) for name in late})
    records.extend(_copy_and_rehearse(home, root, sorted(late), seconds, directories))
    check_current(home, selected, exclude, identities)
    pending = root / "manifest.partial"
    with pending.open("x") as stream:
        json.dump(dict(schema=2, verified=time.time(), oversized=oversized, inventory=known,
                       excluded=sorted(exclude), copy_last=sorted(late), identities=identities, stores=records),
                  stream, indent=2)
        stream.flush()
        os.fsync(stream.fileno())
    # Persist the entire store hierarchy before exposing the manifest.
    for directory in sorted(directories, key=lambda p: len(p.parts), reverse=True):
        sync_directory(directory)
    pending.rename(root / "manifest.json")
    sync_directory(root)


def verify(home, destination, *, integrity_only=False):
    """Re-prove a published manifest without writing: every store discovered now is recorded
    or was excluded, and every recorded snapshot keeps its size and digest.

    Returns the recorded stores the home no longer has."""
    root = destination.resolve()
    if not (root / "manifest.json").is_file():
        raise ValueError("No manifest.json: the snapshot is incomplete")
    manifest = json.loads((root / "manifest.json").read_text())
    if not isinstance(manifest, dict) or manifest.get("schema") not in (1, 2) or not isinstance(manifest.get("stores"), list):
        raise ValueError("Unsupported manifest")
    try:
        recorded = {record["path"]: record for record in manifest["stores"]}
    except (KeyError, TypeError):
        raise ValueError("Unsupported manifest") from None
    if not recorded or len(recorded) != len(manifest["stores"]):
        raise ValueError("Empty or duplicate manifest stores")
    excluded = manifest.get("excluded", [])
    if manifest["schema"] == 2:
        inventory = manifest.get("inventory")
        late = manifest.get("copy_last", [])
        if (not isinstance(inventory, list) or not isinstance(excluded, list)
                or not isinstance(late, list)
                or not all(isinstance(p, str) for p in inventory + excluded + late)
                or not set(late).issubset(recorded) or not set(late).issubset(inventory)
                or set(recorded).intersection(excluded)):
            raise ValueError("Invalid inventory")
        require_coverage(inventory, recorded, excluded)
    elif excluded:
        raise ValueError("Unsupported exclusions")
    for name, record in sorted(recorded.items()):
        source = member(root / "stores", name)
        if source.stat().st_size != record["bytes"] or digest(source) != record["sha256"]:
            raise ValueError(f"Snapshot checksum mismatch: {name}")
    if integrity_only:
        return []
    if manifest["schema"] != 2 or not isinstance(manifest.get("identities"), dict):
        raise ValueError("No store identities for current coverage, use --integrity-only")
    return check_current(home.resolve(strict=True), recorded, excluded, manifest["identities"])


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("home", type=Path)
    parser.add_argument("destination", type=Path, nargs="?", help="new directory outside the home")
    parser.add_argument("stores", nargs="*", help="store paths relative to the home; omit with --all")
    parser.add_argument("--all", action="store_true", help="snapshot every discovered store")
    parser.add_argument("--exclude", action="append", default=[], metavar="STORE",
                        help="discovered store covered by another backup; recorded in the manifest")
    parser.add_argument("--copy-last", action="append", default=[], metavar="STORE",
                        help="copy and rehearse this generated store after the other stores")
    parser.add_argument("--oversized", type=int, default=DEFAULT_OVERSIZED, metavar="BYTES",
                        help="size from which the inventory flags a store as oversized (default: %(default)s)")
    parser.add_argument("--inventory", action="store_true", help="list the discovered stores and exit")
    parser.add_argument("--json", action="store_true", help="print the inventory as JSON")
    parser.add_argument("--integrity-only", action="store_true",
                        help="check only the saved files with --verify, ignoring the live home")
    parser.add_argument("--verify", action="store_true",
                        help="check a published manifest against a fresh inventory and exit")
    args = parser.parse_args(argv)
    try:
        if args.integrity_only and not args.verify:
            parser.error("--integrity-only requires --verify")
        if args.copy_last and (args.inventory or args.verify):
            parser.error("--copy-last applies only to a new snapshot")
        if args.inventory:
            if args.destination or args.stores or args.verify or args.all or args.exclude:
                parser.error("--inventory takes only a home")
            found = discover(args.home.resolve(strict=True), args.oversized)
            if args.json:
                print(json.dumps(found, indent=2))
            else:
                for record in found:
                    flags = ("oversized " if record["oversized"] else "") + " ".join(record["sidecars"])
                    print(f"{record['bytes']:>14}  {flags:<20}  {record['path']}")
                print(f"{len(found)} stores, {sum(record['bytes'] for record in found)} bytes")
        elif args.verify:
            if not args.destination or args.stores or args.all or args.exclude or args.json:
                parser.error("--verify takes a home and a destination")
            gone = verify(args.home, args.destination, integrity_only=args.integrity_only)
            if args.integrity_only:
                print("Saved snapshot digests verified. Current coverage was not checked.")
                return 0
            print(f"Verified {args.destination} covers the current inventory"
                  + (f"; no longer in the home: {', '.join(gone)}" if gone else ""))
        else:
            if not args.destination or args.verify or args.json or bool(args.stores) == args.all:
                parser.error("snapshot needs a destination and either store paths or --all")
            snapshot(args.home, args.destination, None if args.all else args.stores,
                     exclude=args.exclude, oversized=args.oversized, copy_last=args.copy_last)
    except (ValueError, OSError, sqlite3.Error, KeyError, TypeError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
