# Coordinate the existing gateway watchdog with maintenance

Use this wrapper for a Linux systemd user watchdog that is already responsible for recovery of one Git-backed Hermes home. It does not schedule another task or start a new controller. The existing service still owns the tick and runs the original checked Bash script.

The updater stops the gateway while it applies code, synchronizes dependencies and builds assets. The service can be inactive for several minutes during this work. Starting it in that interval can load a partially updated runtime, even if the final update receipt records success.

## How the guard works

1. Resolve the Git common directory for the service's exact installed worktree. A shared lock on its existing `hermes-update.lock` excludes updater writers while allowing other shared readers.
2. Take the existing profile lifecycle lock exclusively and the home drain-owner lock in shared mode. The gateway's drain protocol requires the home lock even if a runtime-directory lock is also available. Check that contract against the installed generation before using this guard.
3. When any lock is busy, defer until the next ordinary tick. Treat an orphaned update, lifecycle or drain record as an alert. Leave it for the owner's recovery procedure. The guard never removes records or invents a lock file.
4. Check the installed watchdog mode, owner and SHA-256. Load the verified bytes into an anonymous temporary file before starting Bash. Bash inherits the three lock descriptors so the locks survive termination of the Python guard alone. Preserve the watchdog's output and exit status. A healthy tick is silent.

This wrapper only covers writers that participate in these protocols. It does not authorize manual restarts, changes of deployment branch, forced recovery, or a second watchdog. Monitor the existing user unit for failed ticks. Any persistent lock contention or missing binding needs investigation.

## Installation and rollback contract

A source review alone does not authorize activation. Bind the approved external controller, actor, installation, user unit, generation, window and rollback transaction first. Check that the effective script uses the selected home and synchronous service commands and needs neither positional arguments nor stdin. Check the unit's startup deadline against its existing recovery budget. Keep its timer, sandboxing, marks and monitoring intact.

Verify these prerequisites before switching the unit and after changing the installation.

- Use Git 2.32 or newer for absolute paths and configuration isolation. Run `git -C "$source" rev-parse --path-format=absolute --show-toplevel --git-common-dir` as the service user. Match the source to the supervisor, running gateway and updater. A second checkout may have its own unrelated lock.
- All three lock files must already be regular files owned by the service UID with a single link. Check the Git common directory for `hermes-update.lock` and the canonical home for `.lifecycle_transaction_lease.lock` and `hermes-gateway-drain-owner-<profile>.lock`. The profile is the first 16 hex digits of SHA-256 over the canonical home path bytes. Verify every participant keeps these inodes in place. Never create a missing file merely to pass this check.
- Verify the installed updater holds the exclusive checkout lock through stop, apply, dependency sync and startup. Confirm the lifecycle writer takes an exclusive lock and no service holds a shared lifecycle lock during ordinary operation. Confirm the drain owner must lock the home file even when a runtime-directory lock is available. Check for other stop or drain paths outside these protocols.
- Require a writable private temporary directory and a synchronous watchdog that neither unlocks the inherited descriptors nor starts background processes. Descendants can retain the locks until they exit. Inspect the entire service control group when diagnosing contention.
- Require `KillMode=control-group` or `mixed` and verify the entire watchdog process group is accounted for on interruption. Stop the unit as a group. A submitted systemd job can outlast its client. Check outstanding jobs and actual gateway identity before retrying an interrupted operation.

Use a private, versioned copy of the reviewed wrapper. The existing service can call it through an approved `ExecStart` override. The invocation takes absolute canonical paths and the digest of the approved original watchdog. Substitute the verified values in this example.

```text
/usr/bin/python3 -IB /absolute/path/autoheal_guard.py --home /absolute/profile --source /absolute/checkout --watchdog /absolute/old-watchdog --sha256 REVIEWED_WATCHDOG_SHA256
```

Before switching, capture previous unit contents, drop-ins, hashes, permissions and enablement. Verify the supervisor still uses the same profile, launcher, code and Git common directory. Ensure no competing transaction, update, active watchdog tick or pending drain can overlap the change. Verify the effective unit and original watchdog after the switch. Confirm a healthy natural tick is quiet and leaves the existing recovery mark and gateway generation unchanged. Observe a real future update independently for a deferral and correct resumption. Never cause an outage to manufacture evidence.

On failure, the same authorized controller must revert only its own override if the installed bytes still match, restore the original unit configuration and read back the original timer and service state. Preserve newer edits and all recovery evidence. An unexpected marker or changed digest requires owner reconciliation.

## Investigate a missed recovery

Check the last service result, journal, timer deadline, gateway PID, heartbeat and active systemd jobs. A failed tick or recurring deferrals can leave the gateway without recovery. Ensure monitoring covers both before enabling the guard. A single deferral during maintenance is expected. If deferrals persist past the maintenance window, identify the lock holder and transaction owner before intervention. For an orphaned marker, preserve it and use the owner's recovery procedure. Never delete a lock or force a competing start.

An updater with a three-second contention wait may return busy during a recovery that takes three or ten seconds plus the systemd job. Check the recovery result and update receipt before retrying through the normal update process. For a binding error, compare the named file, effective user and deployed revision against the installation record. Run the Git check locally as that user for full diagnostics. Journal messages omit raw Git errors. Change the watchdog and its expected digest together in the same reviewed transaction.

## Isolated verification

Run `python3 -B -m pytest -q -p no:cacheprovider tests/gateway-autoheal`. Tests use temporary files, a synthetic linked Git checkout and a harmless Bash script. They require no service manager, network or running Hermes process.
