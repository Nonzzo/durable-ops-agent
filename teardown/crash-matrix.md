# Crash matrix

Three agents, stopped at the same points around one rollback. 360 trials on one laptop, 2026-12-20, kind with
Kubernetes 1.37.0, Temporal server 1.32.2, `temporalio` 1.38.0. The model is scripted.

| Agent | Progress saved by | Rollback |
|---|---|---|
| Naive | A file, written after each step | `kubectl rollout undo` |
| Temporal + `undo` | Temporal | `kubectl rollout undo` |
| Durable | Temporal | One guarded write ([rollback.py](../durable/rollback.py)) |

## Broken version left running, out of 20 trials

| Agent stopped | Naive | Temporal + `undo` | Durable |
|---|---|---|---|
| Not at all | 0 | 0 | 0 |
| Killed just before the rollback | 0 | 0 | 0 |
| Killed 0 to 100 ms after sending it | 2 | 6 | 0 |
| Killed after it, before recording it | **20** | **20** | 0 |
| Killed 0 to 3 s into checking the fix | 0 | 0 | 0 |
| Frozen just before the rollback, woken after the incident closed | **20** | 7 | 0 |

- Every one of these 75 failures was the rollback running twice. Every trial ended with an answer, so no incident
  was lost.
- In the frozen rows, all 27 failures happened after the agent had reported the incident **fixed**. Nothing was left
  watching.
- The durable agent was stopped 100 times with no damage. That doesn't prove zero: with 100 trials, the true rate
  could still be up to about 3%.

## Why Temporal didn't stop a frozen worker

A worker asks Temporal for work and waits for the reply. A frozen worker still has that request open, so Temporal can
hand it the retry of its own stuck step. Logging each attempt showed this order:

| Time | What happened |
|---|---|
| 0 s | The worker freezes just before the rollback (attempt 1) |
| 20 s | Attempt 1 times out. Temporal hands attempt 2 to the same frozen worker |
| 43 s | Attempt 2 times out too. A healthy worker runs attempt 3: fixed |
| 56 s | The frozen worker wakes. The SDK cancels attempt 1, but attempt 2 looks new, so it runs `undo` again: broken |

When the healthy worker got attempt 2 instead, nothing went wrong: the SDK cancelled attempt 1 in time. So the result
depended on which worker asked first. In the same situation, the durable agent's late attempt found its key on the
Deployment and answered "already applied by an earlier attempt".

**Check in yours:** freeze a worker (`kill -STOP`) just before it changes something, let another one finish the job,
then wake it (`kill -CONT`).

## Limits

- The kill rates within the 100 ms window depend on how fast this laptop runs kubectl. Read them as "can happen".
- The naive agent trusts its notes when it restarts. One that investigated again from scratch would avoid some of
  these failures, but not a change made between its check and its write.
- One kind of action, one cluster node, one Temporal server that never went down.
- An earlier run of 360, before the approval step existed, gave the same table except for the 100 ms row (1, 7 and 0).
- Killing the agent while it waits for approval is covered in the [approval tests](approval-gate.md).

## Reproduce

`make matrix` runs one trial of each case in about 90 seconds. `make matrix TRIALS=20` runs all 360 in about 20 minutes.
Each trial is saved as a line of JSON in `results/`.
