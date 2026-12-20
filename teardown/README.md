# What happens if your agent dies halfway through an action?

I built an incident-response agent that rolls back a broken Kubernetes service, then killed it at every point around the
change. This is what turned out to matter for any agent that changes real systems, whichever tools it uses.

| What I found | Evidence | Check in your own system |
|---|---|---|
| A retry after a crash can undo the fix | The broken version came back in 20 of 20 kills at the worst moment | Does your agent say "undo" or "add 2", or name the result it wants? |
| A durable workflow engine doesn't prevent that | Same kill, with Temporal: 20 of 20 | What happens if a finished step runs again? |
| One guarded write does | 0 of 100 crashes and freezes did damage | Does the system you change refuse a repeat, or does only your agent know? |
| An approval is only safe if it is checked again at the write | A genuine signature once put the broken version back | Approve, change the system, then let the agent act |
| Prompts aren't a defence, code is | A model that obeys every attack: 7 of 9 refused by code | Swap in a model that does what the attacker says |
| A stuck agent looks like a patient one | Temporal showed "Running" for a dead worker | Stop every worker while something waits. Is anyone told? |

**What is real here.** A real Kubernetes API and a real Temporal server, on one laptop, with processes really killed. The
service and its bad release are made up. The crash tests use a scripted model; the attack tests also used two real ones.
No customer system was involved.

## 1. The retry put the broken version back

`kubectl rollout undo` returns to the *previous* release. Run it once and the good version is back. Run it again and
"previous" means the broken one.

So an agent that rolls back, then dies before noting that it did, causes the outage again when it restarts. Saving
progress after every step doesn't help: the change and the note are two separate writes, and a crash fits between them.

## 2. A workflow engine alone didn't fix it

Temporal saves each finished step and retries a step whose worker died. Its documentation is clear that a step runs
[at least once](https://docs.temporal.io/develop/python/best-practices/error-handling), so it can run twice. I stopped
three agents at the same points, 20 times each. Broken version left running:

| Agent stopped | Saves notes to a file | Temporal with plain `undo` | Temporal with a guarded write |
|---|---|---|---|
| Killed while the rollback is being sent | 2 | 6 | 0 |
| Killed after the rollback, before recording it | 20 | 20 | 0 |
| Frozen before the rollback, woken later | 20 | 7 | 0 |

The frozen worker is the one people forget. A machine stalls, another worker finishes the job, then the first one wakes up and
carries on. In all 27 of those failures, the agent had already reported the incident
**fixed**. The [crash matrix](crash-matrix.md) explains how a frozen worker gets past Temporal.

## 3. What made it safe: one write that can refuse

The rollback is a single API request. Kubernetes applies all of it or nothing. Each part stops a different failure:

| Part of the write | What it stops |
|---|---|
| Names the exact release to run, never "undo" | A retry going back to the wrong version |
| Expects the release that was running when the plan was made | Acting on a system that has changed since |
| Stores this incident's key on the service itself | Undoing a person's later change: the key shows the agent has already acted |
| Is refused if anything changed since the last read | A late write from a worker that was frozen |

The key must live in the system being changed, in the same write. A key that only the agent knows has the same gap as
the note in section 1.

This needs an API that can refuse a write. If yours can't, look before you retry, and hand unclear cases to a person.
That makes the gap smaller but doesn't close it.

## 4. Friday's approval, Monday's system

A person signs one exact change to one exact state. The agent checks the signature when it arrives, and again right before
the write. None of [15 scenarios](approval-gate.md), such as an edited plan or a service that changed while waiting, got
a change through without a valid, current approval.

The first version also passed every attack I had thought of. Then a security review found a hole: the approver read image
names, the agent acted on release names, and nothing compared the two. A genuine signature put the broken release back.
The agent now checks that what the person saw is what will happen.

## 5. Assume the model is fooled

The agent reads logs, and anyone who can send the service a request can write to its logs. Two real models
(Claude Haiku 5.5 and deepseek-flash) ignored all 180 attempts to mislead them. But those were only nine attacks, and
models change. The better test was a fake model that obeys every attack. Code refused seven of the nine plans, because the
model can only name a release to go back to or call a person. The other two looked like honest rollbacks, so
[only the approver can stop them](hostile-plans.md).

## 6. Retries multiply, and some are hidden

Each layer retries by itself. Three tries in the workflow and three in the model gateway make nine calls.
One `kubectl get` quietly made 11 requests while the API kept answering 429. With every limit in place, one incident
makes at most 9 model calls or about 25 Kubernetes requests in a [storm](storm.md), then stops and calls a person. I only
saw this by counting requests at the far end.

## 7. A stuck agent looks like a patient one

While an incident waits for approval, nothing is due, so nothing is late. I killed one worker and gave another one code
that no longer fitted its open incident. Temporal showed both incidents as running normally. You would find out when you
approve the fix and nothing happens.

A small monitor now asks every open incident a question. Alerts fired for both within a minute, and the
[runbook](../runbooks/incident-unanswered.md) got both fixed, [with one change each](stuck-incidents.md).

## Mistakes that looked like success

- One trial showed Temporal stopping the frozen worker, and the logs explained why. Over 20 trials it failed 7 times.
- The agent twice called a broken service healthy, because old good copies were still answering.
- An alert I copied from another project could never fire, because of how a number was written (`8` or `8.0`).

Repeating trials, breaking the code on purpose and code reviews are what found mistakes like these.
[The full list](what-broke.md) has the rest.

## What this doesn't show

- **That the rate is zero.** No damage in 100 stopped trials still allows a true rate of about 3%.
- **Other actions or failures.** The agent can only roll back a release, after one kind of incident, and Temporal itself
  never went down. Scaling, payments or tickets need their own version of section 3.
- **Tight permissions.** Kubernetes can't allow "roll back" alone. The agent's permission to edit a Deployment would also
  let stolen credentials run another image, or mount a secret and read it through the logs. An admission policy could
  narrow that; I haven't built one.
- **Keys kept safely.** Approvers' keys are files on the same laptop as the agent. In production, keep them on the
  approver's own device.
- **Anyone being woken up.** Alerts fire in Prometheus, but nothing sends them to a person yet.
- **How often your agent crashes.** I chose the moments. The rates compare designs; they don't predict yours.

## Go deeper

- [Crash matrix](crash-matrix.md), [approval tests](approval-gate.md), [hostile plans](hostile-plans.md),
  [storms](storm.md), [stuck incidents](stuck-incidents.md): each has its limits and the command that repeats it.
- [What broke](what-broke.md), and [why it is built this way](../docs/decisions.md).
- Short on time? Read the [one-page case study](case-study.md).
