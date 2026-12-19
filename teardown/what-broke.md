# What broke

## Milestone 0
- **The agent said "fixed" while the broken release was running.** Its check was 10 quick requests straight after the
  rollout, and old good pods were still answering. It now needs 3 seconds of steady success.
- **`undo` erased our annotation.** An idempotency key stored on the Deployment disappears if the rollback is done
  with `kubectl rollout undo`.
- **The first key test proved nothing.** A text replacement had renamed the container, so no second release was ever
  deployed and the key "survived". Check that the setup worked before believing the result.
