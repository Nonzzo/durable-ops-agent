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
