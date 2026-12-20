# Approval gate

We tried to get the agent to act without a valid, current approval: 15 scenarios on a real local cluster, 2026-12-20.
All went as expected. The bad release counts as "left running" where the right answer was to stop and call a person.

| What happened | Agent's changes | Result |
|---|---|---|
| Approved | 1 | Fixed |
| Rejected | 0 | Closed as rejected |
| Nobody answered | 0 | Handed to a person |
| Approved after the request expired | 0 | Refused: the incident is closed |
| Approved by someone not on the list | 0 | Refused and recorded |
| Approved by someone using an approver's name | 0 | Refused: not that approver's signature |
| Approval signed for an edited plan | 0 | Refused: different plan |
| Approval from an earlier incident, sent again | 0 for the new incident | Refused: different plan |
| The same approval sent five times at once | 1 | Fixed once |
| Someone deployed another release while waiting | 0 | Refused: not the release that was approved |
| Someone fixed it, then broke it again, while waiting | 0 | Refused: the release was redeployed |
| Approved, but the worker was down until the approval was too old | 0 | Refused: too old to act on |
| Worker killed while waiting, then approved | 1 | Fixed |
| Worker killed after the fix, then someone undid the fix | 1 | Handed to a person, not fixed again |
| After a real fix, a forged plan showed the approver "broken to good" while naming the releases the other way round | 0 for the forged plan | Refused: not the releases that were shown |

Each scenario ran once in this table. `make prove-approval` repeats them in about 45 seconds.

## How it works

1. The agent proposes one exact change: this release, at this revision, to that release.
2. The approver sees it and signs it with their own key. The signature covers everything they were shown.
3. The agent checks the signature when the decision arrives, **and again right before the write**. The second check is
   what stops a Friday approval being used on Monday, and it also catches anyone who skips the workflow.
4. Every proposal, decision, refusal and change goes into an append-only log. If an approval can't be logged, nothing is
   changed.

**Check in yours:** approve an action, stop the agent before it acts, deploy something else, and start it again. Does it
still act?

## Two holes a security review found

Both needed access to Temporal, which has no login here. Both are fixed, and have tests that failed before the fix.

- **The approver could be shown one change and sign another.** The plan held image names for people and release names for
  the machine, and nothing checked that they matched. On the real cluster, a genuine signature put the broken release
  back. The agent now compares them right before the write, and `make approve` reads the cluster itself, shows what
  really changes and won't sign a plan that doesn't fit.
- **A refused approval could still lead to a write.** To recognise its own earlier change, the agent read the cluster
  once to excuse a refused approval, then again to act. If someone ran `undo` in between, a forged request got through.
  We reproduced this in a test with a simulated cluster, not live. Both decisions now use the same read.

**Check in yours:** is what the approver reads the same data the machine acts on, or just a label next to it?

## Limits

- **Keys on one laptop prove little.** Each approver's private key is a file that only the Mac user can read, with no
  passphrase. Anything running as that user could sign. In production, keep keys on the approver's own device.
- **The approver list is a local file.** Whoever can edit it decides who can approve.
- **The log shows edits, not every kind of tampering.** Each line holds the hash of the one before. Someone with write
  access could rebuild the whole file or cut lines off the end. Sending a copy elsewhere would fix that.
- **The failure count and the reason come through Temporal.** Someone with access to it could make up both, and talk an
  approver into a real but unneeded rollback.
- One approval is enough. There is no two-person rule.
