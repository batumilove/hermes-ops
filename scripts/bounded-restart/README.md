# Bounded restart controller

`hermes_bounded_restart.py` is the external gateway restart controller extracted from
`hermes_cli/bounded_restart.py` at hermes-agent `cae58536`. The package does not
activate itself. Follow the cutover conditions before retiring the built-in copy.

This directory is the package. It is consumed the way every other hermes-ops
surface is consumed, as a reviewed commit, and its installer places it on the
gateway host under the account that runs the gateway. Nothing here updates
hermes-agent or replaces its updater.

| Path | Role |
| --- | --- |
| `hermes_bounded_restart.py` | The sealed controller: manifest validation, the dependency-injected state machine, the Linux user-systemd backend and the CLI. One file on purpose: a manifest seals `controller.sha256` over the executing bytes. |
| `SOURCE.json` | Provenance pin: source repo, commit, content hashes, the allowed divergences, the borrowed gateway contracts and the cutover conditions. Also names the entry point the installer verifies. |
| `install_bounded_restart.py` | The installer: verifies the package and the gateway's interpreter, then places one content-addressed release under a user-owned prefix. It cannot run a transaction. |
| `tests/bounded-restart/` | Contract, backend and installer tests (no Hermes checkout needed), the native Linux acceptance lane, and parity tests against the source (skipped without a checkout). |

## What was kept

The file is the source with three edits and nothing else:

1. The docstring names the path invocation instead of `python -m hermes_cli.bounded_restart`.
2. The top-level import of the private `hermes_cli._subprocess_compat` is gone.
3. `process_start_time_stdlib` is defined here with that helper's verbatim body, so
   `service_identity` and sealed `old_proc_start_ticks` values are unchanged.

Every other top-level statement is AST-identical to the source, and the parity module
fails when either file drifts. The lifecycle controls therefore carry over unchanged:

- The lifecycle lease is taken before anything else and released on every exit; a failed
  release never hides the primary failure.
- The owned drain marker is written before the handoff window, cleared by its owner before
  runtime acceptance, and preserved when the restart budget was spent without proof.
- Authorization expiry, source identity, service identity and `KillMode` are re-fenced at
  the commit point, before any mutation.
- The restart budget is exactly one. A crash after the commit resumes into verification
  and never restarts twice.
- Every unknown is `BLOCKED`, never a guess: unproven replacement, unproven cgroup exit,
  unavailable runtime acceptance.

## Why it is not a straight port

Only the kernel is free of Hermes. The live backend (`SystemdOperations`) still borrows
three private gateway contracts at call time, exactly as the source does. They are a
security boundary (lease store, drain-marker ownership, control socket), so they are not
re-implemented here:

| Module | Symbols | Borrowed by |
| --- | --- | --- |
| `gateway.lifecycle_lease` | `acquire_lifecycle_lease`, `LifecycleLeaseBlocked` | `SystemdOperations.acquire_lifecycle` |
| `gateway.drain_control` | `acquire_drain_ownership`, `read_drain_request` | `acquire_drain`, `_assert_drain_owned` |
| `gateway.control_socket` | `query_gateway_control` | `_query_gateway` |

The file has no import-time dependency on Hermes. If the gateway package is not
importable in the executing interpreter, the lazy import raises before any mutation:
the lifecycle lease is the first call, so nothing has been written, and a drain taken
later ends the transaction `FAILED` without a restart and clears its uncommitted marker.
The installer refuses such an interpreter up front (its second probe).

## Running it

Requires Linux, a user-systemd `hermes-gateway.service` with `KillMode=control-group` or
`mixed`, and the gateway's own interpreter. Nothing here restarts anything by itself.

```bash
python "$CONTROLLER" --print-controller-sha256    # seal this into controller.sha256
python "$CONTROLLER" --manifest transaction.json  # identity-only preflight, no evidence
python "$CONTROLLER" --manifest transaction.json --execute
python "$CONTROLLER" --manifest transaction.json --recover-only
```

`CONTROLLER` is the installed path the installer prints (below), run with the
gateway's interpreter. The same four commands work on `hermes_bounded_restart.py`
in a checkout. The seal covers the controller bytes regardless of their location.

After authorization expires, use `--recover-only` with the original, unedited
manifest. Matching committed evidence is required before and under a fresh ten-minute
lifecycle lease. This mode only verifies an existing replacement, clears its owned
drain and checks acceptance. It cannot write a new drain, restart or start a service.
An orphaned lifecycle record still requires operator reconciliation before retrying.

`CONTROLLER_VERSION` is still 8 and the manifest schema is unchanged. A manifest sealed
for the hermes_cli file does not validate here (different bytes), so every transaction is
sealed against the file that will execute it.

## Packaging and installation

The reviewed commit is the artifact: hermes-agent pins hermes-ops by full SHA and its
pin test (`tests/test_hermes_ops_pull_budget_pin.py`) holds the lock and the workflows
to one commit, so there is no tarball to sign or mirror. The installer takes this
directory from that checkout and refuses everything it cannot prove.

```bash
# on the gateway host, as the account that runs hermes-gateway.service
: "${GATEWAY_PYTHON:?set the absolute path to the gateway environment Python}"
: "${REVIEWED:?set the reviewed extracted_sha256 from the pinned SOURCE.json}"
CONTROLLER_DIR=scripts/bounded-restart

"$GATEWAY_PYTHON" "$CONTROLLER_DIR/install_bounded_restart.py" --check \
  --controller-sha256 "$REVIEWED" --python "$GATEWAY_PYTHON"
"$GATEWAY_PYTHON" "$CONTROLLER_DIR/install_bounded_restart.py" \
  --controller-sha256 "$REVIEWED" --python "$GATEWAY_PYTHON"
"$GATEWAY_PYTHON" "$CONTROLLER_DIR/install_bounded_restart.py" --verify
```

`--check` runs every fence, including both interpreter probes, and writes nothing.
The default prefix is `~/.local/libexec/hermes-bounded-restart`; `--prefix` names
another absolute, user-owned directory outside the Hermes home. The result is one
content-addressed release and a pointer:

```
<prefix>/releases/<sha256[:12]>/hermes_bounded_restart.py
<prefix>/releases/<sha256[:12]>/SOURCE.json
<prefix>/releases/<sha256[:12]>/SHA256SUMS
<prefix>/current -> releases/<sha256[:12]>
```

What the installer proves before it writes, in this order:

1. It is not root. The v1 backend is user systemd, so the controller runs as the
   gateway's user from a prefix that user owns.
2. The package describes its own bytes: the entry point is a regular file whose
   SHA-256 is `SOURCE.json` `extracted_sha256`, which is also the reviewed
   `--controller-sha256` the operator passes; the file's `CONTROLLER_VERSION` equals the
   pin's `controller_version`; `host_contracts` names a module and its symbols.
3. `--python` is an absolute executable path. It is not resolved: a venv's `bin/python`
   is a symlink whose name selects the venv.
4. The prefix is absolute, not a symbolic link, not `/`, outside `HERMES_HOME`, owned by
   the current account when it exists, and its `current` is a symlink or absent.
5. The gateway's interpreter executes the package file and prints the reviewed digest.
6. The same interpreter imports every `host_contracts` module and finds each symbol.
   The probe inherits no `PYTHON*` variable (it sets only `PYTHONDONTWRITEBYTECODE`, so
   it writes no bytecode into the gateway's installation) and runs from the package
   directory, so a source checkout in the installer's working directory cannot answer
   for the gateway: what resolves is what the gateway's own installation resolves.

A release is written once, into a staging directory, then renamed into place; a
release that already exists must match the package byte for byte or the install stops
before `current` moves. The installer verifies the staged bytes and runs the seal
probe on the final release path before switching `current`. It never deletes a release, never
writes under `HERMES_HOME`, never touches a lifecycle lease or a drain marker, never
calls systemd, and has no code path that runs `--execute`.

The retention rule follows from the seal: evidence binds `controller_sha256` to the
bytes that wrote it, so a transaction that crashed after its restart commit recovers
only through the release it was sealed for. Keep every release until no evidence root
under the operator's control names its digest; until then the recovery command is
`python <prefix>/releases/<sha256[:12]>/hermes_bounded_restart.py --manifest <original>
--recover-only`. Moving to another generation is installing it (both releases remain);
rolling back is installing the earlier one again, which only moves `current`.

## External pins

The hermes-agent component lock and its four reusable workflow callers must name
the same reviewed hermes-ops commit. Check with `tests/test_hermes_ops_pull_budget_pin.py`.
The initial extraction (`35d110e`) lacks the installer. `SOURCE.json` pins the source
blob and SHA-256 at the merged runtime used by the Linux contract workflow.

## Systemd shortcut coupling

Paths that restart or kill the gateway outside the sealed one-restart budget:

- **hermes-agent**: `hermes_cli/gateway.py` (wedged loop: `reset-failed` then
  `restart`), `hermes_cli/update_cmd_maint.py` (blunt `systemctl restart` fallback),
  `hermes_cli/update_cmd_force_stop.py` (`systemctl kill --signal=SIGKILL`),
  `hermes_cli/gateway_supervised_restart.py` (SIGUSR1 drain, exit 75 to an external
  supervisor), `hermes_cli/web_routers/actions.py` (`POST /api/gateway/restart` spawns
  `hermes gateway restart --interrupt`, which supersedes a drain; `POST /api/gateway/drain`
  writes and removes `.drain_request.json` directly).
- **hermes-ops**: `scripts/staging/hermes_staging_socket_diagnostic.py`
  (`docker restart --time 90`), `scripts/deploy/hermes-compose-deploy.sh`
  (`compose stop gateway`), `restart: unless-stopped` in `deploy/compose.yml` and
  `docker-compose.yml`, and the s6 supervision under `docker/s6-rc.d/`. The only systemd
  units here are root system units for the staging diagnostics.

hermes-ops never calls `systemctl --user`: its restarts are container-level, and the
controller's sole live backend is a user unit on the host. A Compose deployment cannot
cut over to this file without a container backend, which v1 does not have.

## Cutover conditions

- Check `.github/workflows/component-contracts.yml` for native Linux tests and parity
  against the pinned Hermes source, including the real filesystem lease.
- Verify the host imports the required modules, can report live PID-bound identity
  and occupancy, and supports the existing lifecycle and drain-owner contracts.
- Verify installation and seal new manifests for the installed bytes. Never change
  historical transaction evidence or transfer a restart budget to another release.
- Only then retire the built-in controller and its tests from the
  `gateway-drain-control-ownership` record. Retain the gateway lifecycle contracts.
  The other restart paths listed above do not share this controller's budget.

## Migration

The order matters: a manifest sealed for bytes that are not installed is refused, and
a committed transaction is recovered only by the bytes that committed it.

1. **Confirm the consumer side.** hermes-agent's lock names a hermes-ops commit that
   contains this package and its pin test passes; parity passes against the pinned
   source; the installer at that commit is reviewed.
2. **Preflight the host.** As the gateway's user, run the installer with `--check` and the
   interpreter for the unit's active Hermes environment. For PM source installs use
   `pm.environments.venv_python(committed_venv(project_root))` from the owning checkout
   and profile, not the bare Python launcher. Stop if no committed environment exists.
   Exit 0 means the package is intact, the
   interpreter prints the reviewed digest and imports every borrowed contract. A missing
   module or symbol means the installed gateway does not expose what the controller
   borrows: stop at condition 2, do not work around it.
3. **Install and record.** Run the installer without `--check`. Record the
   `controller_sha256` line it prints; it equals `SOURCE.json` `extracted_sha256` at the
   pinned commit. `--verify` reports the same digest and `ok: true`.
4. **Seal manifests against the installed file.** `controller.sha256` is that digest and
   `controller.version` is 8. A manifest sealed for `hermes_cli/bounded_restart.py` does
   not validate here, and the reverse holds after the switch: the two files are different
   bytes on purpose.
5. **Run transactions through the installed path.** A byte-identical copy also passes
   the seal check. Using the retained release keeps the matching bytes available for
   recovery. Edited bytes fail validation before the lifecycle lease is taken.
6. **Switch implementations.** hermes-agent drops `hermes_cli/bounded_restart.py` and its
   test paths from `gateway-drain-control-ownership` in the same change that makes this
   file live, so exactly one implementation remains. Until that change, the hermes-agent
   file is the live controller and this one is exercised only by tests.
7. **Roll back by moving the pointer.** Run the installer from the earlier reviewed
   checkout or supply `--package /path/to/earlier/scripts/bounded-restart` with that
   package's reviewed `--controller-sha256` and the gateway's `--python`.
   `current` returns to the earlier release and nothing is deleted. A transaction
   that committed under the later release still recovers only through that later
   release's own path, so retire a release only after no evidence root names its digest.

## Tests

```bash
# From hermes-agent, run the component suite against the compatible checkout.
scripts/run_tests.sh ../hermes-ops/tests/bounded-restart -j 2
```

No test reaches systemd, git, the control socket or the network: those seams are
scripted for every test. Two open on purpose. The installer's probes run for real
against the test interpreter standing in for the gateway's, because only executing
bytes can print their seal. The Linux lane reads the host's own `/proc` and cgroup
entries and is gated by the `platforms` marker the conftest registers, never by a
patched `sys.platform`.

The hermes-agent Linux lane for `hermes_cli/bounded_restart.py` is carried here as:

| hermes-agent test | Carried by |
| --- | --- |
| `test_systemd_lifecycle_lease_binds_exact_candidate_provenance` | backend: `test_lifecycle_lease_binds_the_candidate_provenance` |
| `test_systemd_lifecycle_lease_real_filesystem_seam` | parity: `test_lifecycle_lease_filesystem_seam_matches_the_source` (Linux, with a checkout) |
| `test_systemd_force_kill_types_only_subprocess_failure_as_reconcilable` | backend: `test_only_a_failed_kill_command_is_reconcilable` |
| `test_systemd_occupancy_*`, `test_systemd_bootstrap_*` | controller: the `OCCUPANCY_CASES` table |
| `test_systemd_cgroup_membership_missing_blocks_instead_of_becoming_empty` | Linux: `test_missing_cgroup_membership_blocks_instead_of_becoming_empty` |
| `test_systemd_runtime_acceptance_*`, `test_bootstrap_runtime_acceptance_*` | controller: the `ACCEPTANCE_CASES` table |

The Linux module adds what the hermes-agent lane had no test for: the kernel's own
start time for a live pid, `systemctl show`'s `MainPID` bound to that start time, and
this process's own `cgroup.procs` read through the production path.

To refresh after the source changes: copy the file again, re-apply the three edits,
update the two hashes in `SOURCE.json`, and re-run the commands above. A refreshed file
is a new generation: it is installed beside the previous one, never over it, and
manifests are re-sealed for the new digest.
