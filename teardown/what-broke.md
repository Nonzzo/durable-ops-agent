# What broke

## Milestone 0
- **The agent said "fixed" while the broken release was running.** Its check was 10 quick requests straight after the
  rollout, and old good pods were still answering. It now needs 3 seconds of steady success.
- **`undo` erased our annotation.** An idempotency key stored on the Deployment disappears if the rollback is done
  with `kubectl rollout undo`.
- **The first key test proved nothing.** A text replacement had renamed the container, so no second release was ever
  deployed and the key "survived". Check that the setup worked before believing the result.

## Milestone 1
- **A safety test passed with the safety removed.** We deliberately made the rollback ignore changes between its read and
  its write, and every test still passed: the fake cluster changed at the wrong moment. The test now changes it right
  after the read, and catches the break. The real API server also refused a late write, and let one of five
  simultaneous attempts through.
- **Counting changes by `generation` counts annotations too.** A check reported one change where the agent had made
  none. It was the annotation the check itself had added.

## Milestone 2
- **One trial gave us the wrong conclusion.** In the first run, Temporal protected a plain `undo` from a frozen worker,
  and the SDK's logs seemed to explain why. Over 20 trials it failed 7 times. The explanation was true, but only for
  the first attempt: Temporal had handed the frozen worker a retry as well.

## Milestone 3
- **The agent walked away from a live outage.** Someone fixed and re-broke the service while it waited for approval. It
  sent 10 quick requests, old good pods answered, and it closed the incident as "recovered". It is the same mistake
  as in milestone 0, in a check added later. "Healthy" now means 3 seconds without a failure, everywhere.
- **A genuine signature put the broken release back.** The approver read image names, the agent acted on release names,
  and nothing compared the two. All 14 of our own attacks had passed. A security review found it, and a second hole where
  a refused approval could still reach the write. See [the approval gate](approval-gate.md).
