# net_rollout

Safely roll out one network change across many devices.

Network devices have no atomic multi-device transaction. If a change reaches 340
devices and device 341 drops its SSH session halfway through, the network is left
in a mixed state. `net_rollout` is built to handle that: pre-flight checks,
idempotent changes, bounded concurrency, a circuit breaker, per-device rollback,
crash-safe state and a JSON audit trail.

`net_rollout` does the rollout. `net_lab` is a lab of 500 virtual devices
that you reach over **real SSH**: three in four are IOS-style, one in four
Junos-style, with faults you can switch on. In the default scenario, device 341
drops its session after the first config line.

```
run run-20261031-044110-f9e59d  policy edge-prefixes-v2  status HALTED
  pre-flight: 495 need change, 5 already compliant, 0 unreachable, 0 auth failures
  circuit breaker: 1 failed device(s), threshold 1; last dev-341: session dropped: Connection lost
  devices: NOT_STARTED 135, ROLLED_BACK 1, SKIPPED_COMPLIANT 5, VERIFIED 359
  dev-341   ROLLED_BACK     session dropped: Connection lost | restored: put back 0, removed 1 lines
```

The 359/135 split varies by a device or two between runs. With 20 workers, the
devices already in flight when dev-341 fails always finish. That is by design.

**How the pieces fit together, step by step: [docs/architecture.md](docs/architecture.md).**

**How concurrency works (tasks, workers, why not batches): [docs/design.md](docs/design.md).**

## Run it

```bash
make install      # .venv from uv.lock
make format       # isort and Black
make lint         # isort, Black, flake8 and mypy
make test         # unit + integration tests, real SSH lab, no Docker needed
make test-mongo   # + MongoDB store tests in a throwaway container
make demo         # the full scenario: 500 devices in Docker, about 1 minute
make down
```

Step by step against the Docker lab:

```bash
make up
docker compose run --rm tools net_rollout seed --lab-host lab
docker compose run --rm tools net_rollout plan  edge-prefixes-v2     # pre-flight only
docker compose run --rm tools net_rollout apply edge-prefixes-v2     # halts at dev-341
docker compose run --rm tools net_rollout events <run-id> --device dev-341
docker compose run --rm tools net_rollout resume <run-id> --retry-failed
docker compose run --rm tools net_rollout rollback <run-id>          # operator: undo the run
```

`apply` prints audit events as JSON lines on stdout. Add `-e NET_ROLLOUT_AUDIT_STDOUT=0`
after `run --rm` to see only the summary. Outside Docker, set `NET_ROLLOUT_SSH_PASSWORD`
yourself: there is no default device password.

## The five design points, and where each one lives

### 1. Pre-flight validation and idempotency

- The intent is vendor-neutral and lives in MongoDB (`policies`). Each driver renders it
  into device lines. See `intent.py`.
- Before any change, the whole run is checked: the policy is valid (strict IP parsing, no
  default route, no duplicates), the rendered lines pass a lint, and **every device is
  read once, read-only**. Any auth failure, or too many unreachable devices, aborts the run
  with nothing touched. See `preflight.py`: `run_preflight` and
  `PreflightReport.abort_reasons`.
- Each device is diffed again just before it changes: desired state against live state,
  only inside the part of the config this change owns. No difference means the device is
  skipped. The second `apply` changes nothing on all 500. See `config_diff.py`.
- Adds go before removes. If a run stops halfway, a device has old and new entries,
  never neither.

### 2. Concurrency with safety limits

- asyncio with a fixed pool of workers (`--concurrency 20`). A test proves the lab never
  sees more sessions than the limit.
- A canary wave runs first, one device at a time (`--canary 5`). The pool only starts
  if the canary passes.
- One run at a time, enforced with a lock in MongoDB. Each process has its own lock
  owner, so a second `resume` cannot join a run that is still going. After a crash,
  `resume --force` takes the lock over, and the audit trail records it (`lock_forced`).

### 3. Transient and permanent errors, and the circuit breaker

- `errors.py` sorts every failure into one of two families.
  - **Transient**: timeouts, refused connections, dropped sessions.
  - **Permanent**: authentication failures, rejected commands, a change that fails
    verification.
- Transient errors are retried with exponential back-off and jitter (0.5 s, 1 s, ...),
  **only while nothing has been changed**, which means while connecting and reading. A
  dropped session in the middle of a change is never blindly retried. The device is
  read and restored instead. See `backoff.py`.
- The breaker trips at once on a permanent error, or when failures reach
  `--failure-threshold`. Once it trips, no new device starts, devices in progress
  finish, and the rest are marked `NOT_STARTED`. See `circuit_breaker.py` and `Rollout._wave`.
- If the state store fails, the run stops. If we cannot record state, we do not change
  devices.

### 4. Rollback and state recovery

- Every device has a state machine (`state_machine.py`), and every move is an atomic,
  conditional write to MongoDB:
  `PENDING → SNAPSHOT_TAKEN → APPLYING → APPLIED → VERIFIED`, with the exits
  `FAILED → ROLLING_BACK → ROLLED_BACK | ROLLBACK_FAILED`, plus `SKIPPED_COMPLIANT`,
  `UNREACHABLE` and `NOT_STARTED`.
- **The snapshot is saved before the first command is sent.** The state machine has no
  path from `PENDING` to `APPLYING`.
- "Accepted" is not "correct". After a change, `net_rollout` reads the device back. The
  diff must be empty, nothing outside the change may have moved, and BGP neighbours
  must not drop.
- On any failure `net_rollout` runs the **compensating transaction**: open a fresh session,
  read the live config, compute the diff back to the snapshot, apply it, and read again
  to confirm. It never assumes what state the device is in. See `Rollout._restore`.
- The device's own safety features are used where they exist. Junos-style devices use a
  private candidate and `commit confirmed`, so a dropped session either changes nothing
  or rolls itself back.
- **Crash recovery**: `resume` reads every device left in an unknown state and decides
  from what is really on it: fully applied (record it), untouched (apply again), or half
  applied (restore). See `config_diff.recovery_action` and `Rollout._settle`.
- A device that cannot be settled (unreachable) or restored (`ROLLBACK_FAILED`) gives
  the run the status `NEEDS_ATTENTION`, and the command exits non-zero. A run never
  says `COMPLETED` or `ROLLED_BACK` while a device may be half changed.
- Rolling back 340 good devices is itself a big change, so it is an operator decision:
  `net_rollout rollback <run-id>`.

### 5. Audit logging and observability

- Every event is one JSON document, written to MongoDB (`events`) and printed to stdout,
  ready for Splunk or ELK. Events include `run_started`, `preflight`, `wave_started`,
  `device_state` (with from, to, detail and error kind), `retry` (attempt and wait),
  `breaker_tripped`, `alert` and `run_finished`.
- `net_rollout status <run-id>` shows counts by state, errors by kind, retries, and p50
  and p95 time per device, computed with a MongoDB aggregation.
- `net_rollout events <run-id> --device dev-341` or `--failures` shows one device's story
  without reading CLI logs.

## Layout

```
src/net_rollout/  rollout.py preflight.py device_ssh.py config_diff.py intent.py
                  backoff.py circuit_breaker.py errors.py source_of_truth.py
                  state_machine.py mongodb.py audit.py cli.py
src/net_lab/      device.py (IOS and Junos semantics, faults)  server.py (asyncssh)
lab/scenario.yml  500 devices, which ones are compliant, which ones misbehave
tests/            unit (one file per module)  integration (real SSH lab)  mongodb
scripts/demo.sh   the scenario end to end; CI runs it too
```

## Faults the lab can inject

| Fault | What the device does | What net_rollout does |
|---|---|---|
| `timeout_connects: N` | First N logins hang | Retries with back-off |
| `refuse_auth` | Rejects every login | Pre-flight aborts the run |
| `reject_pattern` | Rejects matching lines, after accepting earlier ones | Restores, breaker trips |
| `drop_after_lines: N` | Drops the session mid-change (IOS: half applied) | Reconnects, restores, breaker trips |
| `drop_after_commit` | Junos: drops after `commit confirmed` | Restores; the device would also revert itself |
| `bgp_drop_pattern` | BGP goes down while a matching line is configured | Verification fails, restores |
| `latency` | Slow management plane | Nothing special: concurrency absorbs it |

## What is mocked, and what a production version adds

- The devices are virtual, not real IOS or Junos. The CLI behaviour that matters is
  modelled: line-by-line commits versus candidate commits, `commit confirmed`, prompts,
  rejections and dropped sessions.
- Lab only: `known_hosts=None` and one shared password. Production pins each device's
  SSH host key and takes credentials from a vault or an AAP credential.
- The intent is a prefix list. A real change would be larger, but `net_rollout` does not
  care. It only diffs lines within a scope.
- Not built: an out-of-band console fallback when SSH stays down, change window checks,
  ServiceNow change records, and NETCONF drivers for structured config.
