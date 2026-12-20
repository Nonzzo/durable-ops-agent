# Runbooks

One page per alert in [slo/incidents.rules.yml](../slo/incidents.rules.yml). Start with `make incidents`: it lists every
open incident, what it is waiting for, and what is wrong with it.

| Alert | Severity | Meaning | Page |
|---|---|---|---|
| IncidentUnanswered | page | No worker can continue an open incident | [incident-unanswered](incident-unanswered.md) |
| IncidentStuckWorking | page | The agent has not finished a step for 10 minutes | [incident-stuck-working](incident-stuck-working.md) |
| ApprovalWaiting | ticket | A fix has waited 30 minutes for a decision | [approval-waiting](approval-waiting.md) |
| ApprovalExpiresSoon | page | The request expires within 30 minutes | [approval-waiting](approval-waiting.md) |
| IncidentMonitorBlind | page | The monitor can't see, so no other alert can fire | [monitor-blind](monitor-blind.md) |

The alerts on the agent's success rate, speed and tool errors come from agent-gateway, and link to
[its runbooks](https://github.com/Nonzzo/agent-gateway/tree/main/slo/runbooks).
