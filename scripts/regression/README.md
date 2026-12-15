# Detached regression suites

Use this for a trusted, independent test run that should survive an SSH disconnect
or gateway restart. It uses a transient user service with no restart policy.
It does not register work with Hermes or protect a changing checkout. Run from
a dedicated snapshot with its own test environment, isolated Hermes home and
runtime, and a reviewed script that runs the suite in the foreground. Keep the
snapshot, interpreter and this ops checkout available through completion.
Never use this for gateway turns, live updates, or tasks needing gateway custody.

The host needs Linux, Python 3.11+, systemd 254+ and an active user manager.
Check `loginctl show-user "$USER" -p Linger` for `Linger=yes` before relying
on logout survival. The service gets the user manager's environment and the
launch directory. Put required setup in the test script. Keep secrets out of
arguments and logs.

```sh
suite=/absolute/path/to/hermes-ops/scripts/regression/suite.py
python3 "$suite" start -- /bin/bash /absolute/path/to/reviewed-suite.sh
# Use the printed ID, even if the client lost its connection during submission.
id=REPLACE_WITH_PRINTED_ID
python3 "$suite" status "$id"
tail -n 50 "$HOME/.local/state/hermes-suites/$id/output.log"
```

Submission confirms the service launch only. Status prints `running` (code 3),
`passed 0`, `failed N` (the child's exit code), or `launch-error 127`.
A signal yields 128 plus its number. An unknown result (code 1) means there
is no receipt or confirmed active service. Check the log and
`journalctl --user -u "hermes-suite-$id.service"` before deciding whether to
submit again. A reboot or forced stop can leave no receipt. A second start
creates a separate run. There is no automatic retry or cleanup.

Each run directory is private (0700). Its argument file, combined output log,
and final JSON receipt are 0600. Retain or remove completed directories under
the host's evidence retention policy.
