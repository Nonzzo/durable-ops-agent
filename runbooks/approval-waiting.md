# ApprovalWaiting and ApprovalExpiresSoon

**Meaning:** the agent has a fix and needs a person to decide. The service is broken until then. Nothing is wrong with
the agent, and this time does not count against its SLOs.

The alert names the service. Put it in every command that has `SERVICE=`; these examples use shop-2.

## Check

```
make incidents
```

If it also reports a PROBLEM, fix that first with [incident-unanswered](incident-unanswered.md). Otherwise a decision
can't be carried out.

## Fix

Decide. Both commands show the exact change first:

```
make approve NAME=yourname SERVICE=shop-2
make reject NAME=yourname SERVICE=shop-2
```

- **The approver is away:** another person in `var/approvers.json` can decide. Never share a key: the audit log would
  name the wrong person.
- **The approval is refused as stale or expired:** the service has changed since the request. Once this incident closes, open a
  new one with `make incident SERVICE=shop-2`.
- **Nobody decides:** the request expires and the incident closes as `needs_human`, with no change made. The service is
  still broken. Run `make incident SERVICE=shop-2` to ask again, or fix it by hand.

## It is over when

The incident closes. `make audit` shows who decided what.
