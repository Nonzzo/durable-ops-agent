# Decisions

## 1. kind for the local cluster
It writes to a kubeconfig inside the project, its Kubernetes version is pinned by digest, and the same cluster can run
in CI. OrbStack's built-in cluster is lighter, but adds itself to the user's own kubeconfig.

## 2. The code checks three things before touching a cluster
An allowlisted context name, an API server on loopback with no proxy, and the ID of the namespace that `make up`
created. A context name alone is only a label.

## 3. Rollbacks will name the exact pod template, not a revision number
Milestone 0 showed that a restored revision gets a new number, so retrying `--to-revision=1` fails after it worked.

## 4. The idempotency key and the change will be one API write, not `kubectl rollout undo`
`undo` replaces the Deployment's annotations with those saved on the old ReplicaSet. We set an annotation, ran `undo`,
and it was gone.

## 5. Approval covers the release and its revision, not `resourceVersion`
`resourceVersion` also changes on status updates, so a crashing service would keep invalidating its own approval. It
is still the right guard for the final write.

## 6. The crash matrix will compare three agents
Naive, Temporal with a plain `undo`, and Temporal with safe actions. The middle one tests whether Temporal alone is
enough. It isn't: see the [crash matrix](../teardown/crash-matrix.md).

## 7. What each guard in the rollback covers
| Guard | Failure it stops |
|---|---|
| Exact target release (pod template hash) | A retry going back to the wrong release |
| Expected current release | Acting on a system that has changed since the plan |
| Key stored on the Deployment, in the same write | A retry undoing someone's later redeploy: the release matches the plan again, so only the key shows we already acted |
| `resourceVersion` test in the same write | A change between our read and our write, including a paused worker that wakes up late |

No outbox: the change and its key are one write, so there is no gap between them to cover.

The gap left by milestone 1 is closed. `kubectl rollout undo` after our fix restores the bad release and erases the key,
so the plan now also names the release's revision number. Kubernetes gives a redeployed release a new one, but not when
it is only scaled or annotated.

## 8. One open incident per service
The workflow ID is the service name, so a repeated alert joins the running incident and two incidents can't change the
same service at once.

## 9. Steps retry five times, then a person takes over
Temporal's default is to retry forever. A failed fix also goes to a person: there is no second automatic attempt.

## 10. Only the rollback action exists so far
Scale and restart come when a test needs them.

## 11. Faults are injected in one place, around kubectl
Every agent talks to the cluster through the same wrapper ([ops/faults.py](../ops/faults.py)), so all are stopped at the
same points. A process can only stop itself. The unsafe Temporal variant lives in `experiments/`, not in the agent.

## 12. Approvals are signed with a key per approver (Ed25519)
A typed name proves nothing. The signature covers the whole request, including the incident's ID, so it can't be used
for an edited plan or another incident.

## 13. The approval is checked again next to the write
The workflow checks it when it arrives. The rollback step checks it again, because days can pass between the two, and
because anyone who can reach Temporal could call that step directly.

The images the approver saw are compared with the cluster's releases at the same point. `make approve` makes its own
check too, with the approver's cluster access, because the plan reaches it through Temporal.

## 14. Two time limits
A request waits 4 hours for a decision by default. Once approved, the change must start within 10 minutes. After
that, a person has to look again.

## 15. The audit log is a local file with a hash chain
Temporal's own history is deleted after a retention period, so it can't be the audit record. No record of the
approval, no change.

## 16. The model proposes, code decides
The model returns a plan of one of two kinds: roll back to a named release, or call a person. Anything else is refused
by code, and the prompt is not counted as a defence. See [hostile plans](../teardown/hostile-plans.md).

## 17. A bad plan is not retried, a busy model is
Asking again after a malformed or hostile reply gives an attacker more tries. It goes to a person. Overload is retried
3 times, at least 10 and then 30 seconds apart: the gateway stops calling a failing provider for 30 seconds.

## 18. The agent may read logs
A model needs evidence, so the agent's role can now list pods and read their logs in its own namespace. It can't delete
anything or ask for a secret directly, but see the known limit below. If the logs can't be read, the incident goes on
without them.

## 19. CI uses recorded replies, not live models
CI needs no keys, costs nothing and can't fail because a provider is down. The replies in `tests/replies.json` came from
Claude Haiku 5.5 and deepseek-flash. They go stale when the prompt changes: run `make try-plans` again then.

## 20. Tests check the path, not only the result
An agent can reach the right state the wrong way, for example by writing before approval. The rules in
[experiments/trajectory.py](../experiments/trajectory.py) read Temporal's history, so they can judge any run.

## 21. Workflow changes must keep open incidents working
Temporal rebuilds an open incident by running the current code against its history, so a new step breaks every incident
that is waiting. New steps go behind `workflow.patched(...)`, and CI replays an incident saved from the previous version
([tests/histories](../tests/histories)).

## 22. The incident monitor is a separate process that reads Temporal
A dead worker can't report that it is dead, and Temporal shows nothing wrong: the incident is only waiting. So the
[monitor](../durable/monitor.py) reads the history itself, and asks every open incident a question every 10 seconds.
To answer, a worker must fit the incident to the code it runs now. That finds a bad deploy while the incident still
waits, instead of when someone approves the fix. If the incident has moved on since, both cases give the same answers,
and only the history shows that the code failed. It changed nothing in the workflow, so open incidents were unaffected.

## 23. Waiting for a person is measured on its own
It does not count in the agent's duration or success. An expired or rejected request is not an agent failure, and
refusing to act on a changed system is not a tool error. Waiting has two alerts of its own.

## 24. The agent SLOs come from agent-gateway, with two fixes
The monitor uses OpenTelemetry's GenAI metric names, so the same rules fit both projects. Two things had to change here:
how the 8-call limit is written (`8.0`), and quiet times, which made the 30-day budget "not a number". Its limit of 8 tool calls
fits: an incident makes 5 at most. Every series starts at zero, because `rate()` can't see a series' first value.
The 30-day budget gives a quiet 5 minutes with one incident the same weight as a busy 5 minutes, so it is not a share of
incidents. The targets are starting points. With a few incidents a day, one failure breaks a percentage, so rely on the
alerts about a single incident.

## 25. Long waits are tested by skipping time
Temporal's test server jumps six days in a moment, and the approval checks use the same clock. This API is marked
experimental, so only tests use it.

## Known limit
The agent can patch Deployments in its namespace. That permission also allows changing an image or mounting a secret,
so it is broader than "roll back, scale, restart". Since the agent may also read logs, someone who steals its
credentials could make a container print a secret and read it back. So don't keep secrets in that namespace. An admission
policy could narrow it. We haven't built one, and the [teardown](../teardown/README.md) says so.
