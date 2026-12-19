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

## Run it

Needs Docker, kind, kubectl and uv.

```
make up
make test
make prove
make down
```

`make up` creates a disposable kind cluster named `durable-ops`, using ports 18081-18084 on localhost. Its credentials
stay in `var/`, and your own kubeconfig is never used.
