# How net_rollout works

There are two programs, which talk over SSH, and a database. One program is the
automation. The other pretends to be the network. The database holds the record.

```
                      ┌───────────────────────────────┐
   you ─── CLI ─────► │  net_rollout (the automation) │
  (net_rollout apply) │                               │
                      │  Rollout ── device_ssh ── SSH ─────► net_lab (the fake network)
                      │    │                          │       500 virtual devices
                      │    │ state, snapshots,        │       dev-001 … dev-500
                      │    │ audit events             │       ports 10001–10500
                      └────┼──────────────────────────┘
                           ▼
                        MongoDB
             inventory · policy · runs · device states · events
```

| Piece | What it is | Stands in for |
|---|---|---|
| **net_lab** (`src/net_lab/`) | An SSH server hosting 500 virtual devices, one port each. Three in four behave like Cisco IOS and one in four like Juniper Junos. Some misbehave on purpose. | Real routers and switches |
| **net_rollout** (`src/net_rollout/`) | The automation. It decides what to change, changes it safely and recovers when things break. | The production Python tool |
| **MongoDB** | The device list, the target policy, and the state and history of every run. | Source of truth and the automation's memory |
| **`lab/scenario.yml`** | One file that describes the network: 500 devices, 5 already updated, and which ones fail and how. | The test plan |

## net_lab: the fake network

Each virtual device has a config (a list of lines) and a CLI that you reach over real
SSH. The two device styles behave differently, and that difference is the point of the
exercise.

- **IOS-style.** Every line takes effect as soon as it is entered. If the session drops
  after line 1 of 3, the device is **half changed**. This is the dangerous case.
- **Junos-style.** Changes wait in a private candidate and only take effect on
  `commit`. A dropped session throws the candidate away. `commit confirmed 2` restores
  the old config by itself unless it is confirmed within 2 minutes.

**Faults** make devices misbehave. In `lab/scenario.yml`:

- dev-120 times out twice, then works.
- dev-217 is slow.
- **dev-341 drops its session after one config line.**

Tests also use these faults: refused login, rejected command, BGP lost after a change,
and a dropped session after `commit confirmed`.

## net_rollout, file by file

| File | Job |
|---|---|
| `source_of_truth.py` | `Device` and `Policy`: which devices exist, and the vendor-neutral change to make |
| `state_machine.py` | The device state machine: the states, which moves are allowed, and run status |
| `intent.py` | Renders the vendor-neutral policy into each vendor's lines, and validates it |
| `config_diff.py` | Compares what a device has with what it should have. Idempotency lives here. |
| `device_ssh.py` | Speaks each vendor's CLI over SSH: read config, apply, commit, confirm |
| `errors.py` | Sorts every failure into **transient** (safe to retry) or **permanent** (stop) |
| `backoff.py` | Exponential back-off with jitter, for transient errors only |
| `circuit_breaker.py` | The circuit breaker: decides when to stop the whole rollout |
| `mongodb.py` | MongoDB access. Every state change is an atomic, conditional update. `RolloutStore` is the interface; tests use an in-memory version of it (`tests/memory_store.py`). |
| `audit.py` | Every event as one JSON document, to MongoDB and stdout |
| `preflight.py` | Checks the whole run before any change: the policy, the drivers, a read-only scan of every device, and the go/no-go gate |
| `rollout.py` | The conductor. Uses all of the above in the right order. |
| `cli.py` | `seed`, `plan`, `apply`, `resume`, `rollback`, `status`, `events` |

## One run, step by step

### 1. Seed

`net_rollout seed` reads `scenario.yml` and writes the 500 devices and the new policy into
MongoDB. From then on, the automation only trusts MongoDB.

### 2. Pre-flight

`net_rollout apply` loads the policy and the device list from MongoDB. Before it changes
anything, `preflight.py` checks the whole run:

- `intent.py` checks the policy. Every prefix must be valid, and 0.0.0.0/0 is not allowed.
- The rollout connects to **all 500 devices read-only**, 20 at a time.
- For each device, `config_diff.py` compares its config with the target: needs change, or
  already done.
- If any login fails, or too many devices are unreachable, the run stops here. Nothing
  is touched.

### 3. Waves

- A **canary wave** comes first: the first 5 devices, one at a time.
- If the canary passes, a **pool of 20 workers** takes the remaining devices from a queue.

### 4. One device's journey

Each worker does this, and writes the new state to MongoDB at every step:

```
PENDING          connect and read the config (retry here if it times out)
  │              diff: nothing to do → SKIPPED_COMPLIANT, done
  ▼
SNAPSHOT_TAKEN   the backup is saved in MongoDB BEFORE any change
  ▼
APPLYING         send only the difference: new lines first, old lines removed last
  ▼
APPLIED          read the device back: change present? nothing else touched? BGP still up?
  ▼
VERIFIED         Junos: final "commit" to confirm. Done.
```

The state machine has no path from `PENDING` to `APPLYING`. The backup always comes
first.

### 5. When something fails (the dev-341 case)

```
APPLYING ── session dropped ──► FAILED
                                  ▼
                            ROLLING_BACK   open a NEW session, read what is really there,
                                  │        work out the difference back to the snapshot,
                                  │        apply it, read again to confirm
                                  ▼
                            ROLLED_BACK    (or ROLLBACK_FAILED → alert a person)
```

Then the failure goes to the **circuit breaker**, which trips.

- No new device starts.
- Devices already in progress finish their own change. This is why the number of
  verified devices is 359 on one run and 360 on another.
- Every device still waiting is marked **NOT_STARTED**, and its config is untouched.

Retries happen only while nothing has changed: connecting and reading. A session that
drops during a change is never retried blindly. The device is read and restored instead.

### 6. Afterwards

A person decides what happens next.

- `status <run>`: counts by state, errors by kind, retries, and time per device.
- `events <run> --device dev-341`: that device's full story.
- `resume <run> --retry-failed`: continue once the problem is fixed.
- `rollback <run>`: undo the whole run, if the team decides that is needed.
- `--force` on either: take the lock from a process that crashed while holding it.
- A run in `NEEDS_ATTENTION` has a device that may be half changed, or that could not
  be restored. `status` says so and lists the device; a person checks it before anything
  else.

## Why it is split this way

- **State lives in MongoDB, not in memory.** If the script crashes at device 200,
  `resume` reads the records and carries on. A device left mid-change is read first, then:
  - fully applied: recorded as `VERIFIED`
  - untouched: changed again
  - half applied: restored to the snapshot
- **SSH sessions are separate from the rollout.** `rollout.py` never knows CLI syntax.
  A new vendor is one new `Session` class in `device_ssh.py`.
- **The store has one interface and two versions.** Tests use the in-memory store in
  `tests/memory_store.py`, so they are fast. Real runs use MongoDB.
- **The lab is a separate program, reached over real SSH.** The rollout cannot cheat. It
  sees timeouts, dropped sessions and rejected commands the way it would on a real
  network.

## How it is checked

- **Unit tests** (`tests/unit/`, one file per module) cover the pure logic: config diff,
  retry, circuit breaker, state machine and error sorting.
- **Integration tests** (`tests/integration/test_rollout.py`) start a small lab inside
  the test and run the real rollout over SSH, with one test per scenario: the dev-341
  drop, syntax rejection, BGP loss, Junos commit confirmed, crash and resume, the
  concurrency limit, and the audit trail.
- **Mongo tests** (`tests/integration/test_mongodb.py`) check atomic transitions,
  the lock and the aggregation summary against a real MongoDB.
- **`scripts/demo.sh`** runs the full 500-device story in Docker, and fails if any step
  ends the wrong way. CI (`.github/workflows/ci.yml`) is set up to run all of the above.

## In one sentence

The rollout reads every device first, changes only the difference, saves a backup and
the state before each step, stops everything at the first real failure, and restores
any device it touched, based on what it reads, never on what it assumes.
