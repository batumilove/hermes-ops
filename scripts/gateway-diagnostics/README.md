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

Run both commands from the gateway's trusted source checkout as its service
user, with the same profile and private baseline. Set `gateway_python` to the
absolute interpreter path in the gateway's active managed environment. Set
`ops` to the reviewed operations checkout and `approved_sha` to the full
40-character commit approved for deployment. This example uses the shared VM
gateway's feed, `main` on the fork. Confirm the remote and explicit feed for
your installation. Local tracking information can be absent or stale.
The previous receipt ID, when available, is used only to detect reuse. Verification
requires a new successful receipt matching both commits.

```sh
set -eu
private_dir=$(umask 077 && mktemp -d)
baseline=$private_dir/gateway.json
feed=$(git ls-remote --exit-code origin refs/heads/main)
expected_commit=$(printf '%s\n' "$feed" | awk '
  $2 == "refs/heads/main" { sha = $1; matches++ }
  END { if (matches != 1) exit 1; print sha }
')
test "$expected_commit" = "${approved_sha:?set the approved deployment SHA}"
PYTHONPATH="$PWD" "$gateway_python" -B "$ops/scripts/gateway-diagnostics/update_acceptance.py" "$baseline" --capture
```

Recheck the approved feed immediately before using the included updater.
Keep the restrictive recovery umask local to the backup commands. Use the
service's normal permission policy for dependency preparation.
When the replacement reports ready, resolve `gateway_python` again from that
process. Keep the original `baseline` and `expected_commit` for verification.

```sh
PYTHONPATH="$PWD" "$gateway_python" -B "$ops/scripts/gateway-diagnostics/update_acceptance.py" "$baseline" --target "$expected_commit"
```

The reader checks the default systemd user gateway, its scheduler, current
adapter writers, served profiles and the latest update receipt. A nonzero exit
means evidence is missing or inconsistent. Investigate before proceeding.
A successful comparison covers process replacement and dependency sync.
Check backup coverage, idle admission, dashboard health, preserved local
changes and real conversation delivery separately. The reader never initiates
an update or restart.
