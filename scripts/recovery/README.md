# Pre-update SQLite recovery

Use this companion when the quick backup omits large databases. It accepts explicit store paths without a size cap. It never updates the application, restores over a live store, stops a service, or rotates earlier copies. Use Python 3.11+ with SQLite on a POSIX host. Choose a private, trusted destination outside the live home, preferably on independent storage.

```sh
umask 077
python3 scripts/recovery/sqlite_snapshot.py "$HERMES_HOME" "$recovery_dir/before" \
  state.db lcm.db profiles/shopping/state.db
```

Inventory every served profile and open database before choosing the list. Include other active stores, such as Kanban boards. A WAL reader pins committed pages during the copy. Allow extra room for concurrent writes and monitor available space. Each database has a separate read point. Coordinated cross-store recovery requires a quiescent window.

Require a zero exit and a new manifest.json. Compare its paths with the inventory. A directory without a manifest is incomplete. Leave it for investigation and use a new destination next time. The tool copies each snapshot to scratch, verifies SHA-256 and runs an uncapped SQLite quick_check on that separate copy. Keep the manifest digest separately with the deployment receipt. Protect these files as production data.

Record the original commit, local patch, dependency locks, settings, profile customizations and service definitions separately. For a restore drill use a disposable home and the matching runtime. Recheck hashes, inspect session continuity, then reconcile newer writes before considering live recovery. Never overlay a snapshot on a live database or reuse its WAL. Use the included Hermes updater for the actual upgrade.
