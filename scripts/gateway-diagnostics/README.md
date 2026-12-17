# Gateway shutdown diagnostics

Run the reader as the gateway user against the profile that owns the evidence.
It needs Python 3.11 or later, not a running gateway or a Hermes installation.

```sh
python3 -B scripts/gateway-diagnostics/gateway_diagnostics.py --home "$HERMES_HOME" --lives 3
python3 -B scripts/gateway-diagnostics/gateway_diagnostics.py --home "$HERMES_HOME" --json
```

The reader checks the drain record sequence, digests and generation. It correlates
the lifecycle sentinel, runtime status, drain marker, residual process census and
watchdog headers. It does not print stack dumps or message bodies. Work identifiers
require `--identifiers`; keep those reports private. Even the default report includes
local paths, process metadata and adapter names.

Exit 0 means no warnings, 1 means inspect the findings, and 2 indicates a usage
error or missing profile. Old evidence can outlive a healthy replacement. An
omission means the snapshot is incomplete, not that the unseen work is gone.
This tool is not an admission check or permission to restart a gateway.

## Check a genuine source update

Run this from the trusted Hermes checkout with its committed Python environment,
the gateway user's profile and the same private baseline path both times.
Set `ops` to the reviewed operations checkout. Use a new path in a private directory.

```sh
PYTHONPATH="$PWD" python -B "$ops/scripts/gateway-diagnostics/update_acceptance.py" "$baseline" --capture
# After the included updater completes and the new gateway reports ready
PYTHONPATH="$PWD" python -B "$ops/scripts/gateway-diagnostics/update_acceptance.py" "$baseline" --target "$expected_commit"
```

The reader checks the default systemd user gateway, its scheduler, current
adapter writers, served profiles and the latest update receipt. A nonzero exit
means evidence is missing or inconsistent. Investigate before proceeding.
A successful comparison covers process replacement and dependency sync.
Check backup coverage, idle admission, dashboard health, preserved local
changes and real conversation delivery separately. The reader never initiates
an update or restart.
