# Design: how concurrency works

A run is neither "500 tasks at once" nor "batches of 20". The answer is different
for each phase of `apply`.

## Phase 1: pre-flight creates 500 tasks, and 20 of them can work at once

`src/net_rollout/rollout.py`, `Rollout.preflight`:

```python
semaphore = asyncio.Semaphore(self.options.concurrency)    # 20

async def probe(device):
    async with semaphore:    # wait here until one of the 20 slots is free
        ...connect, read config, diff...

await asyncio.gather(*(probe(device) for device in devices))   # 500 coroutines at once
```

`gather` creates **500 tasks** at once, one per device. Each task must get a slot
from the semaphore before it opens an SSH session, so at most **20 sessions** are
open at any moment. The other 480 tasks wait. A waiting task holds no connection
and uses almost no memory.

This is fine for pre-flight because it is read-only. There is nothing to stop
halfway, so it never has to cancel anything.

## Phase 2: the change uses 20 workers and a queue

`src/net_rollout/rollout.py`, `Rollout._execute` and `Rollout._wave`:

```python
canary_devices = devices[:5]
other_devices = devices[5:]
# canary wave: concurrency 1   → 1 worker,  5 devices
# main wave:   concurrency 20  → 20 workers, 490 devices

queue = deque(devices)

async def worker():
    while queue and not breaker.tripped:   # check before taking each new device
        device = queue.popleft()
        await self._device(...)            # one device, start to finish

await asyncio.gather(*(worker() for _ in range(min(concurrency, len(devices)))))
```

For the main wave there are **20 tasks**, the workers, sharing one queue of 490
devices. Each worker takes a device, finishes it completely, then takes the next
one. It is a **pool**, not batches.

```
Batches of 20 (not what it does):
  batch 1: dev 1-20   ███████████████████░  wait for the slowest one...
  batch 2: dev 21-40                       ████████████████████  wait again...

Pool of 20 workers (what it does):
  worker 1:  dev-006 ██ dev-026 ███ dev-046 ██ ...
  worker 2:  dev-007 ███████ (slow dev-217) dev-051 ██ ...
  worker 3:  dev-008 ██ dev-028 ██ dev-048 ███ ...
  ...        a free worker takes the next device at once
```

## Why the change phase uses workers and not 500 tasks

**1. Stopping is clean.** When dev-341 trips the circuit breaker, every worker
checks `breaker.tripped` before it takes its next device. The 20 in-progress devices
finish their own change or rollback, and nothing new starts. With 500 tasks waiting
on a semaphore, the waiting ones would have to be cancelled, and a task cancelled at
the wrong moment could be interrupted mid-change. With workers, the devices that
never started are simply still in the queue. They are marked `NOT_STARTED`.

**2. No waiting for the slowest device.** With fixed batches of 20, one slow device
holds up the other 19. dev-217 adds 0.3 seconds to every command. With a pool, only
the worker handling dev-217 waits, and the other 19 keep going.

**3. Order is predictable.** Devices come off the queue sorted by name, so the run
moves through the network roughly in order. This is why the breaker trips at about
device 341 with about 360 devices done.

## Summary for a 500-device run

| Phase | Tasks created | Doing work at once |
|---|---|---|
| Pre-flight probe | 500 (one per device) | at most 20 (semaphore) |
| Canary wave | 1 worker | 1 device (5 in total, one after another) |
| Main wave | 20 workers | at most 20 devices |
| `rollback <run>` (operator) | one per changed device | at most 20 (semaphore) |

The operator rollback uses the semaphore style, like pre-flight, because it has no
circuit breaker. When devices are being put back to a known good state, every device
should be finished, not stopped early.

## How the limit is checked

The integration test `test_concurrency_limit_is_respected` counts open SSH sessions
in the lab, and asserts that the peak never goes above the limit.

Change the limit with `--concurrency`:

```bash
net_rollout apply edge-prefixes-v2 --concurrency 50
```
