# Pre-update SQLite recovery

Run this routine before every update: inventory, snapshot, verify. The companion accepts
store paths without a size cap. It never updates the application, restores over a live
store, stops a service, or rotates earlier copies. Use Python 3.11+ with SQLite on a POSIX
host. Choose a private, trusted destination outside the live home, preferably on independent
storage.

```sh
(
  set -eu
  umask 077
  python3 scripts/recovery/sqlite_snapshot.py "$HERMES_HOME" --inventory
  python3 scripts/recovery/sqlite_snapshot.py "$HERMES_HOME" "$recovery_dir/before" --all
  python3 scripts/recovery/sqlite_snapshot.py "$HERMES_HOME" "$recovery_dir/before" --verify
)
```

Commands exit zero on success, 1 on operational errors and 2 on argument errors.
An incomplete selection fails before copying. Errors during copying or rehearsal can
leave an incomplete directory.

## Inventory

Use `--inventory` for a table or `--inventory --json` for machine-readable records.
Discovery checks files ending in `.db`, `.sqlite` or `.sqlite3` for a SQLite header or
an empty main file with a sidecar. It searches the home and each visible profile root,
including their cron, gateway, insights, kanban, plugins and state directories. It
descends only one level beneath state to avoid archived evidence. Kanban includes
all board directories. Hidden directories, nested logs, backups, state-snapshots,
node_modules, __pycache__ and linked plugin packages are skipped.

Compare the inventory with the deployment's previous manifest and open databases.
For custom locations outside this scope, pass an explicit list including both the
discovered stores and the extra home-relative paths. The flag `--all` selects only
discovered stores. The oversized flag marks main plus WAL sizes at or above
`--oversized` bytes (default 100 MiB). Sidecar suffixes are listed separately.

## Refusals

The run stops instead of shrinking coverage:

- A symlinked store, sidecar or managed directory, or an unreadable managed directory.
- A store path that is absolute, leaves the home, resolves elsewhere or is not a regular file.
- An explicit list that omits a discovered store (`Incomplete coverage`). Name a store that
  another backup already holds with `--exclude <path>`; an exclusion must match a discovered
  store and is recorded in the manifest next to the full inventory.
- A destination that exists, is a symlink or lies inside the home.

## Snapshot and verification

Allow extra room for concurrent writes and monitor available space. A WAL reader pins
committed pages during the copy. Each database has a separate read point. Coordinated
cross-store recovery requires a quiescent window.

### Databases replaced by a scheduled refresh

An Insights refresh can replace `insights/summary.db` while the tool rehearses
larger databases. If the inventory includes this generated store, use the
following snapshot command in place of the ordinary `--all` command above.

```sh
python3 scripts/recovery/sqlite_snapshot.py "$HERMES_HOME" "$recovery_dir/before" \
  --all --copy-last insights/summary.db
```

Repeat `--copy-last STORE` for each such store. Each must be discovered and
included. The tool copies and rehearses the other stores first, then records
the current identities of the named stores, copies them and rehearses those
copies. It records the selection in the manifest's `copy_last` field. All
stores still undergo the final coverage and identity checks.

Run the normal `--verify` immediately. A replacement after a store's own copy
still invalidates its coverage, even if the new database has the same name and
size. Use a fresh destination and a window that allows verification to finish
before the next refresh. Keep the original directory for diagnosis.

### Manifest and integrity checks

The tool copies each snapshot to scratch, verifies SHA-256 and runs an uncapped SQLite
`quick_check` on that separate copy. It repeats the coverage check before publishing `manifest.json` (schema 2):
the discovered `inventory`, the `excluded` stores, the `oversized` threshold and, per store,
path, bytes, SHA-256 and timing. Keep the manifest digest separately with the deployment
receipt. Protect these files as production data.

`--verify` is read-only. It re-runs the inventory, refuses when the manifest lacks a store
the home now serves (a profile or board created after the snapshot: take a new one), and
re-checks the size and SHA-256 of every recorded snapshot. Stores the home no longer has
are reported, not refused, since the snapshot still holds them.

Keep the live layout stable from inventory through verification. The manifest
records device and inode numbers and, where available, birth times for copied and
excluded stores. A replacement at the same path invalidates coverage. These checks
cannot detect every inode reuse or in-place overwrite. Reconfirm external backups
for exclusions. Retired exclusions are reported without blocking verification.

For historical snapshots, including schema 1, use
`python3 scripts/recovery/sqlite_snapshot.py "$HERMES_HOME" "$archive" --verify --integrity-only`.
This checks saved sizes and SHA-256 digests without reading the home. Only a full
`--verify` with recorded store identities qualifies a snapshot for a current update.

A directory without `manifest.json` is incomplete. Leave it for investigation and use a new
destination next time. Never overlay a snapshot on a live database or reuse its WAL.

## Restore drill

Record the original commit, local patch, dependency locks, settings, profile customizations
and service definitions separately. For a restore drill use a disposable home and the
matching runtime. Recheck hashes, inspect session continuity, then reconcile newer writes
before considering live recovery. Use the included Hermes updater for the actual upgrade.
