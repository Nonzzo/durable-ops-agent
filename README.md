# durable-ops-agent

An incident-response agent that can be killed at any moment and never does the same damage twice. Work in progress.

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
| Killed while the rollback is being sent | 1 of 20 | 7 of 20 | 0 of 20 |
| Killed after the rollback, before recording it | 20 of 20 | 20 of 20 | 0 of 20 |
| Frozen before the rollback, woken later | 20 of 20 | 7 of 20 | 0 of 20 |

The [crash matrix](teardown/crash-matrix.md) has every case, why a frozen worker gets past Temporal, and the limits.

The model is scripted for now, and there is no approval step yet, so this must only run on the disposable cluster.

## Run it

Needs Docker, kind, kubectl, uv and the Temporal CLI.

```
make up
make test
make prove
make prove-durable
make matrix
make down
```

To kill it by hand, run `make break`, then use three terminals:

| Terminal | Command |
|---|---|
| 1 | `make temporal` |
| 2 | `make worker CRASH=after-rollback`, and once it dies, `make worker` |
| 3 | `make incident` |

The retry starts about 20 seconds after the kill, when Temporal gives up on the dead worker. The incident's history is
at http://127.0.0.1:8233.

`make up` creates a disposable kind cluster named `durable-ops`, using ports 18081-18098 on localhost. Its credentials
stay in `var/`, and your own kubeconfig is never used. To look around with kubectl:

```
kubectl --kubeconfig var/kubeconfig-admin -n demo get pods
```
