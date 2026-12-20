# IncidentUnanswered

**Meaning:** an incident is open, and no worker can continue it. The service is still broken, and approving the fix
would do nothing. Temporal's own page shows nothing wrong, because the incident is only waiting.

**Safe to know:** nothing is lost. Temporal has every finished step, and a restarted worker never repeats a change.

The alert names the service. Put it in every command that has `SERVICE=`; these examples use shop-2.

## Check

```
make incidents
```

If a worker was started or stopped in the last 10 seconds, run it again: the first answer can be out of date.

| It says | Cause | Do |
|---|---|---|
| `no worker answers` | The worker is dead, frozen, or can't reach Temporal | A |
| `the worker's code does not fit this incident` | A new version was deployed that can't replay this incident | B |

## A. No worker

1. Start one: `make worker SERVICE=shop-2`.
2. If it stops again at once, read its error. The usual ones: Temporal is not running (`make temporal`), or the
   cluster is gone (`make up`).

## B. The code does not fit

1. Stop the new worker.
2. Find the last commit that worked, which is the one before the deploy: `git log --oneline -- durable`.
3. Start that version from its own folder, so your checkout stays untouched. Put its ID in place of `GOOD_COMMIT`:
   ```
   git worktree add --detach ../durable-ops-previous GOOD_COMMIT
   ln -s "$PWD/var" ../durable-ops-previous/var
   cd ../durable-ops-previous && uv run python -m durable.worker --service shop-2
   ```
4. When the incident has closed, remove that folder, the link first:
   ```
   rm ../durable-ops-previous/var
   git worktree remove ../durable-ops-previous
   ```
5. Before deploying the new version again, put its new step behind `workflow.patched(...)`, as
   [the workflow](../durable/workflow.py) does for `read-logs`.

## C. If no fitting version can be started

Close the incident and open a new one. The agent checks the service again and asks for a new approval; an old approval
can't be used for it.

```
make timeline SERVICE=shop-2
temporal workflow terminate --address 127.0.0.1:7233 --workflow-id incident-shop-2 --reason "no worker version fits"
make incident SERVICE=shop-2
```

Read the timeline first. If `apply_rollback` is in it, even as `no result yet`, the change may have been made: check
what is running before you approve anything new.

## It is over when

`make incidents` says `answers normally`, and the alert clears within about 10 seconds. It can take longer after bad
code if the incident had moved on, for example because someone approved it: Temporal tries again with growing pauses.
After 4 minutes of bad code, it took 2 more. The incident may still need its
approval: `make approve NAME=yourname SERVICE=shop-2`.
