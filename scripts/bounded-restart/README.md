# Bounded restart controller (ops extraction candidate)

`hermes_bounded_restart.py` is the hermes-agent bounded gateway restart controller,
extracted from `hermes_cli/bounded_restart.py` (hermes-agent `85392c13`,
content hash pinned in `SOURCE.json`). It is an **additive candidate**:
nothing invokes it yet, and the live controller stays in hermes-agent.

| Path | Role |
| --- | --- |
| `hermes_bounded_restart.py` | The sealed controller: manifest validation, the dependency-injected state machine, the Linux user-systemd backend and the CLI. One file on purpose: a manifest seals `controller.sha256` over the executing bytes. |
| `SOURCE.json` | Provenance pin: source repo, commit, content hashes, the allowed divergences, the borrowed gateway contracts and the cutover conditions. |
| `tests/bounded-restart/` | Contract tests (no Hermes checkout needed) and parity tests against the source (skipped without a checkout). |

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
importable in the executing interpreter, the lazy import raises, the transaction ends
`FAILED` or `BLOCKED` without a restart, and an uncommitted drain marker is cleared.

## Running it

Requires Linux, a user-systemd `hermes-gateway.service` with `KillMode=control-group` or
`mixed`, and the gateway's own interpreter. Nothing here restarts anything by itself.

```bash
python hermes_bounded_restart.py --print-controller-sha256    # seal this into controller.sha256
python hermes_bounded_restart.py --manifest transaction.json  # identity-only preflight, no evidence
python hermes_bounded_restart.py --manifest transaction.json --execute
python hermes_bounded_restart.py --manifest transaction.json --recover-only
```

After authorization expires, use `--recover-only` with the original, unedited
manifest. Matching committed evidence is required before and under a fresh ten-minute
lifecycle lease. This mode only verifies an existing replacement, clears its owned
drain and checks acceptance. It cannot write a new drain, restart or start a service.
An orphaned lifecycle record still requires operator reconciliation before retrying.

`CONTROLLER_VERSION` is still 8 and the manifest schema is unchanged. A manifest sealed
for the hermes_cli file does not validate here (different bytes), so every transaction is
sealed against the file that will execute it.

## External pins

- **hermes-agent to hermes-ops.** `.github/batumi-components.lock.yaml` pins `hermes-ops`
  at `16bf4bce5dd876d9fc29dd7278e076287c0fdb37`. `deploy-compose.yml`,
  `promote-compose.yml`, `stack-ci-shadow.yml` and
  `staging-telegram-socket-diagnostics.yml` call it by that SHA, and
  `tests/test_hermes_ops_pull_budget_pin.py` guards it. This revision is in the remote
  main branch's history but predates the controller. Publish the controller before
  updating the lock and workflow pins together.
- **hermes-agent patch queue.** `.github/batumi-patches.yaml`, patch
  `gateway-drain-control-ownership`, lists `hermes_cli/bounded_restart.py` and
  `tests/hermes_cli/test_bounded_restart_controller.py` among its own paths and runs them
  through `scripts/run_tests.sh`. The controller is one file of a larger drain and lease
  contract, not a standalone tool.
- **Source state.** `SOURCE.json` records the exact source commit, Git blob and SHA-256
  for the host controller that uses `process_start_time_stdlib` for Linux process identity.
- **Precedent.** On `origin/main`, `plugins/honcho-ops/SOURCE.json` and
  `.github/workflows/honcho-ops.yml` check out a pinned hermes-agent ref and run the ops
  contracts through `scripts/run_tests.sh`. The same shape applies here.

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

All of these hold before the ops copy becomes the live controller. None was done here.

1. The pinned source is reachable in published hermes-agent history and passes parity.
2. The installed gateway still exposes the three borrowed modules and the `status` and
   `identify` shapes the controller parses (`occupancy.*`, `writer_pid`, `code_sha`), and
   still accepts the drain principal `bounded-handoff-force-restart` and the lease purpose
   `bounded-restart`.
3. A reviewed installer places the file on the host, in the pattern of
   `scripts/deploy/install-hermes-deployment-controller.sh`, and runs it with the
   gateway's interpreter on a Linux user-systemd host.
4. Every transaction manifest is sealed with this file's `--print-controller-sha256` and
   `controller.version` 8.
5. hermes-ops is published, and hermes-agent moves the component lock off `16bf4bce`
   together with its pin tests.
6. `gateway-drain-control-ownership` drops `hermes_cli/bounded_restart.py` and its test
   paths in the same change as the switch, so exactly one implementation remains. Its
   native Linux-lane tests are carried by `tests/bounded-restart`.
7. The shortcuts above are either routed through the controller or stay documented as
   outside the budget.

Until then the hermes-agent file is the only controller. This copy exists so the move is
a tested, reviewable step rather than a rewrite.

## Tests

```bash
# contracts only; any interpreter with pytest
python -m pytest tests/bounded-restart -q -p no:cacheprovider

# contracts plus parity against the sibling checkout, in the Hermes test environment
cd ../hermes-agent && scripts/run_tests.sh ../hermes-ops/tests/bounded-restart -q
```

No test reaches systemd, git, the control socket or the network: the process and URL
seams are closed for every test.

To refresh after the source changes: copy the file again, re-apply the three edits,
update the two hashes in `SOURCE.json`, and re-run both commands.
