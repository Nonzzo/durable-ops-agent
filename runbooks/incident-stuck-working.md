# IncidentStuckWorking

**Meaning:** it is the agent's turn, and it has not finished a step for 10 minutes. Every step has a time limit and a
limit on retries, and the slowest takes about 6 minutes, so this should not happen.

The alert names the service. Put it in every command that has `SERVICE=`; these examples use shop-2.

## Check

```
make incidents
make timeline SERVICE=shop-2
```

1. If `make incidents` reports a PROBLEM, use [incident-unanswered](incident-unanswered.md). It is the likely cause.
2. Otherwise, the timeline shows the unfinished step as `no result yet`. Open the incident on
   http://127.0.0.1:8233 and look at "Pending Activities": it shows the step being tried and its last error.

## Fix

- The error names the model or Kubernetes: fix that. The agent goes on by itself, or gives up and calls a person.
- No error, and nothing changes: stop the worker and start it again. This is always safe.
- Don't wait for the agent if users are affected. Fix the service by hand: the agent sees that the release has
  changed and leaves it alone.

## It is over when

the timeline shows a new step, or the incident is closed.
