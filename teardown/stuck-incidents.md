# Incidents that get stuck while they wait

An incident can wait hours for an approval. What if its worker dies in that time, or someone deploys new code? We tried
both on the real cluster (2026-12-20), with the real monitor, Prometheus and alert rules.

| Incident | What we did while it waited | What Temporal showed | Alert | After the runbook |
|---|---|---|---|---|
| shop-1 | Killed its worker | Running, nothing wrong | Fired: `no_worker` | Resolved, 1 change |
| shop-2 | Deployed code with a new step that old incidents don't have | Running, nothing wrong | Fired: `code_does_not_fit` | Resolved, 1 change |
| shop-3 | Nothing | Running | None | Resolved, 1 change |

Both alerts fired about 50 seconds after we changed the workers, 30 of them the rule's own delay. They cleared 6 to 11
seconds after the right workers started. Four runs, 47 to 53 seconds. [The runbook](../runbooks/incident-unanswered.md) has the steps.

## What we learned

- **A dead worker and a healthy wait look the same.** Temporal still listed the dead worker, and no step was overdue,
  because the incident had nothing to do. You would find out when you approve the fix and nothing happens.
- **Ask the incident a question.** A healthy worker answers at once. With no worker there is no answer in 5 seconds. With
  code that doesn't fit, the question fails at once and names the mismatch.
- **Keep waiting time out of the agent's numbers.** Otherwise a slow approver looks like a slow agent, and the alert
  goes to the wrong person.

**Check in yours:** stop every worker while something waits for approval. Does anyone get told?

## One incident, step by step

We killed the worker twice: while it waited, and just after the rollback, before it could record it.

```
+  0.0s  alert received, incident opened
+  0.4s  investigate: done
+  0.5s  read_logs: done
+  0.5s  propose: done
+  0.5s  waiting for a person, for at most 4 hours
+ 15.5s  another worker took over and replayed 34 events          <- first kill, at about 1 s
+ 15.6s  decision accepted after 15 s
+ 15.7s  investigate: done
+ 36.7s  apply_rollback: attempt 2 started; the one before: no answer in time      <- second kill
+ 36.9s  apply_rollback: done, "already applied by an earlier attempt"
+ 36.9s  another worker took over and replayed 61 events
+ 40.1s  verify: done
+ 40.1s  closed: resolved
```

The agent worked for 25 seconds and waited for a person for 15. Kubernetes saw one change. The 21 seconds before the
second attempt are Temporal's time limit for the dead worker. Process names are left out and some lines shortened;
`make timeline` prints the full version for any incident.

## Waiting for days

With time skipping, an incident waited six days for its approval. It then finished the fix, both with its worker running
all along and with no worker for those days. After a week without an answer it closes and changes nothing. An approval for a
service that changed over the weekend is refused. Incidents saved from the two versions before this one still open with
today's code. These run in `make test`, on a fake cluster.

## Limits

- Alerts show up in Prometheus only. Nothing sends them to a person yet: that needs Alertmanager and somewhere to send to.
- The monitor runs on the same machine as everything else. `IncidentMonitorBlind` fires if it stops, but not if
  Prometheus stops too.
- It misses a worker that answers questions but hangs on its steps, until the 10-minute alert.
- The monitor does not count incidents that close while it is off.
- `make prometheus` was only tried on macOS with OrbStack. On Linux the container can't reach the monitor as it is set up.
- The runbook goes back to the old code. Temporal can also run both versions side by side (worker versioning); we
  don't use that.

`make prove-alerts` repeats the first part in just over a minute and costs nothing.
