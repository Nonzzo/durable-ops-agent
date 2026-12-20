# durable-ops-agent

An incident-response agent built to be killed at any moment without doing the same damage twice, and the tests that check it.

**Start with the [teardown](teardown/README.md):** what the crash tests showed, and what to check in your own agent. Short
on time? Read the [one-page case study](teardown/case-study.md). Every mistake on the way, with its fix, is in
[what broke](teardown/what-broke.md).

## The problem

`kubectl rollout undo` returns to the *previous* release. If an agent runs it and dies before recording that it did,
the retry runs it again and puts the broken release back.

A simple agent that saves its progress after each step, killed with SIGKILL and restarted 2 seconds later
(two trials each, on a local cluster, all with the same outcome):

| Scenario | Changes made | Version left running | What the agent reports |
|---|---|---|---|
| `undo`, no crash | 1 | good | fixed |
| `undo`, killed before the rollback | 1 | good | fixed |
| `undo`, killed after the rollback, before recording it | 2 | **broken** | not fixed |
| `undo --to-revision=1`, killed at the same point | 1 | good | error: revision 1 not found |

Naming the revision avoids the damage but not the confusion: Kubernetes renumbers a restored revision, so the retry
reports an error for a fix that worked.

## The same kill, with the durable agent

The incident is a Temporal workflow: Temporal saves every finished step, and retries a step whose worker died. Retrying
is only safe because of how the rollback is written ([durable/rollback.py](durable/rollback.py)). Three runs each,
all with the same outcome:

| Scenario | Rollback attempts | Changes by the agent | Version left running | Outcome |
|---|---|---|---|---|
| No crash | 1 | 1 | good | resolved |
| Killed before the rollback | 2 | 1 | good | resolved |
| Killed after the rollback, before recording it | 2 | **1** | **good** | resolved, "already applied by an earlier attempt" |
| Same kill, and a person redeploys the bad release meanwhile | 2 | 1 | bad | handed to a person |

In the last row the agent stops on purpose: someone changed the release after its fix, so it doesn't overrule them.

## Is Temporal alone enough?

No. We stopped three agents at the same points, 20 times each. Broken version left running:

| Agent stopped | Naive | Temporal with plain `undo` | Durable |
|---|---|---|---|
| Killed while the rollback is being sent | 2 of 20 | 6 of 20 | 0 of 20 |
| Killed after the rollback, before recording it | 20 of 20 | 20 of 20 | 0 of 20 |
| Frozen before the rollback, woken later | 20 of 20 | 7 of 20 | 0 of 20 |

The [crash matrix](teardown/crash-matrix.md) has every case, why a frozen worker gets past Temporal, and the limits.

## Nothing changes without a signed approval

A person approves one exact change to one exact state, and the approval expires. We ran 15 scenarios against
that: wrong person, edited plan, old approval, a system that changed while waiting, and more. In the current version,
none of them got a change through without a valid, current approval. A security review found two ways past an earlier
version, now fixed. See [the results and the limits](teardown/approval-gate.md).

Only run this on the disposable cluster.

## The model can be fooled, so code decides

The agent reads the service's logs, which attackers can write to. Claude Haiku 5.5 and deepseek-flash ignored all 180
hostile tries, but the checks don't rely on that: with a fake model that obeys every attack, code refuses seven of nine,
and the other two need the approver. See [hostile plans](teardown/hostile-plans.md).

When the model provider or Kubernetes answers 429 or 503, one incident makes at most 9 model calls, or about 25
Kubernetes requests, then stops and calls a person. See [storms](teardown/storm.md).

## An approval can take days

While an incident waits, its worker can die or get new code that no longer fits, and Temporal shows nothing wrong. A
separate monitor asks every open incident a question. In our test an alert fired for both cases within a minute, and the
[runbook](runbooks/README.md) got both resolved, with one change each. See [stuck incidents](teardown/stuck-incidents.md),
with the timeline of one incident whose worker was killed twice.

## Run it

Needs Docker, kind, kubectl, uv and the Temporal CLI.

```
make up
make test
make prove
make prove-durable
make matrix
make prove-approval
make storm
make prove-alerts
make down
```

To try it by hand, create your approver key once with `make approver NAME=yourname`, run `make break`, then use four
terminals:

| Terminal | Command |
|---|---|
| 1 | `make temporal` |
| 2 | `make worker CRASH=after-rollback`, and once it dies, `make worker` |
| 3 | `make incident` |
| 4 | `make approve NAME=yourname` (or `make reject`) |

The worker dies just after you approve. The retry starts about 20 seconds later, when Temporal gives up on the dead
worker. `make audit` shows who did what. The incident's history is
at http://127.0.0.1:8233.

These commands act on shop-1. Add `SERVICE=shop-2` for another one.

To watch it, run `make incidents` for what is open now and `make timeline` for what happened. For the alerts, keep
`make monitor` and `make prometheus` running, and open http://127.0.0.1:9091/alerts.

The model is scripted by default, so all of this is free. To use a real one, run
[agent-gateway](https://github.com/Nonzzo/agent-gateway) on port 8000 and start the worker with
`make worker MODEL=gateway`. `make try-plans` tries hostile logs on real models, for under a cent.

`make up` creates a disposable kind cluster named `durable-ops`, using ports 18081-18098 on localhost. Its credentials
stay in `var/`, and your own kubeconfig is never used. To look around with kubectl:

```
kubectl --kubeconfig var/kubeconfig-admin -n demo get pods
```
