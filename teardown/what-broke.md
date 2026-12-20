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

## Milestone 4
- **The agent gave up on a busy model in 6 seconds.** It obeyed the provider's "retry after 1 second" and used up all its
  tries. See [storms](storm.md).
- **`kubectl` made 11 requests where we had counted one.** It retries 429 by itself. Only our time limit contained it.
- **A storm that refused nothing passed for a working one.** With half the requests failing at random, the only request
  got through. The test now always refuses the first.
- **A budget test passed with the check removed.** The example also had a long wait, which was refused for another
  reason. It took a second example with a short wait to test the budget rule itself.
- **Adding one step would have broken every waiting incident.** Temporal replays old incidents with the new code, and the
  steps no longer matched: they could not be approved any more. All our tests started fresh incidents, so none noticed.
  A code review did.
- **One log line could become two.** Python's `splitlines()` also splits on rare characters that a user can send, so an
  attacker could forge a line that looked like the service's own. A single unreadable byte would also have stopped the
  incident.
- **The step checker accepted a refused approval.** It looked at whether the check ran, not at what it answered.

## Milestone 5
- **Our telemetry blamed the wrong thing.** A plan the checks refused was counted as a failed tool step, because we read the
  innermost error and not the one we had named. The first test of the numbers found it.
- **A runbook command failed when we followed it.** `temporal workflow terminate` sometimes could not
  connect to its default address, `localhost`. With `127.0.0.1` it always did. We didn't find out why. The automated
  test used its own steps, so it had passed.
- **The runaway alert could never fire.** The copied rules look for `le="8"`, and Prometheus stores `8.0`. Our tests fed
  the rules made-up numbers for only one of the three SLOs. The same gap hid an error budget that was never a number.
- **The alert named the wrong cause once someone approved.** Bad code then looks exactly like a missing worker. We had only
  tested incidents that were still waiting. The first fix made every dead worker look like bad code, which only the
  run on the real cluster showed.
- **The runbook always acted on shop-1.** The alert named shop-2, but the commands took no service. A code review found
  this and the two above.
- **The experiment's bad deploy never started.** Temporal can't load a workflow from the script being run, so the first run
  saw a missing worker where we expected wrong code. The monitor was right and the experiment was wrong.

## Milestone 6
- **An approval test failed, and the agent was right.** In the test, a person runs `undo` just after the agent's fix. Kubernetes
  numbers releases a moment after a change, so an `undo` in that moment can pick the release already running and do
  nothing: 3 of 6 tries when we repeated it. The test counted a change that never happened. It now waits first, and
  fails if the person's command changes nothing. The same trap exists for a real person who runs `undo` too quickly.
