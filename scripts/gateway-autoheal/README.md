# Coordinate the existing gateway watchdog with maintenance

Use this wrapper for a Linux systemd user watchdog that is already responsible for recovery of one Git-backed Hermes home. It does not schedule another task or start a new controller. The existing service still owns the tick and runs the original checked Bash script.

The updater stops the gateway while it applies code, synchronizes dependencies and builds assets. The service can be inactive for several minutes during this work. Starting it in that interval can load a partially updated runtime, even if the final update receipt records success.

## How the guard works

1. Resolve the Git common directory for the service's exact installed worktree. A shared lock on its existing `hermes-update.lock` excludes updater writers while allowing other shared readers.
2. Take the existing profile lifecycle lock exclusively and the home drain-owner lock in shared mode. The gateway's drain protocol requires the home lock even if a runtime-directory lock is also available. Check that contract against the installed generation before using this guard.
3. When any lock is busy, defer until the next ordinary tick. Treat an orphaned update, lifecycle or drain record as an alert. Leave it for the owner's recovery procedure. The guard never removes records or invents a lock file.
4. Check the installed watchdog mode, owner and SHA-256. Pass only those verified bytes to Bash while maintaining the locks until the synchronous tick returns. Preserve its output and exit status. A healthy tick is silent.

This wrapper only covers writers that participate in these protocols. It does not authorize manual restarts, changes of deployment branch, forced recovery, or a second watchdog. Monitor the existing user unit for failed ticks. Any persistent lock contention or missing binding needs investigation.

## Installation and rollback contract

A source review alone does not authorize activation. Bind the approved external controller, actor, installation, user unit, generation, window and rollback transaction first. Check that the effective script uses the selected home and synchronous service commands and needs neither positional arguments nor stdin. Check the unit's startup deadline against its existing recovery budget. Keep its timer, sandboxing, marks and monitoring intact.

Use a private, versioned copy of the reviewed wrapper. The existing service can call it through an approved `ExecStart` override. The invocation takes absolute canonical paths and the digest of the approved original watchdog. Substitute the verified values in this example.

```text
/usr/bin/python3 -IB /absolute/path/autoheal_guard.py --home /absolute/profile --source /absolute/checkout --watchdog /absolute/old-watchdog --sha256 REVIEWED_WATCHDOG_SHA256
```

Before switching, capture previous unit contents, drop-ins, hashes, permissions and enablement. Verify the supervisor still uses the same profile, launcher, code and Git common directory. Ensure no competing transaction, update, active watchdog tick or pending drain can overlap the change. Verify the effective unit and original watchdog after the switch. Confirm a healthy natural tick is quiet and leaves the existing recovery mark and gateway generation unchanged. Observe a real future update independently for a deferral and correct resumption. Never cause an outage to manufacture evidence.

On failure, the same authorized controller must revert only its own override if the installed bytes still match, restore the original unit configuration and read back the original timer and service state. Preserve newer edits and all recovery evidence. An unexpected marker or changed digest requires owner reconciliation.

## Isolated verification

Run `python3 -B -m pytest -q -p no:cacheprovider tests/gateway-autoheal`. Tests use temporary files, a synthetic linked Git checkout and a harmless Bash script. They require no service manager, network or running Hermes process.
