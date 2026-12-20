# Storms: 429 and 503 from the model and from Kubernetes

When a provider is overloaded, how many requests does one incident add? We counted them at the far end (2026-12-20),
with a fake provider behind a real copy of agent-gateway, and a proxy in front of the real Kubernetes API.

| Storm | Requests | Our limit | Changes made | Result |
|---|---|---|---|---|
| Model provider: always 429 | 6 | 9 | 0 | Handed to a person after 44 s |
| Model provider: always 503 | 6 | 9 | 0 | Handed to a person after 44 s |
| Model provider: half the calls fail | 2 | 9 | 1 | Fixed |
| Kubernetes: always 429 | 25 | 30 | 0 | Handed to a person after 40 s |
| Kubernetes: always 503, starting at the approval | 25 | 30 | 0 | Handed to a person, 41 s in total |
| Kubernetes: half the requests fail | 30 | 100 | 1 | Fixed |

One run each in this table. Random failures change the "half" rows from run to run. Every run also followed the step
rules in [experiments/trajectory.py](../experiments/trajectory.py).

## What we learned

- **Retries hide in layers, and they multiply.** Temporal tries the model step 3 times, and the gateway tries each call
  up to 3 times: 9 in the worst case. Its circuit breaker cut that to 6.
- **`kubectl` retries without saying so.** One `kubectl get` made 11 requests when the API kept answering 429. With our
  5 retries that would be 55. Stopping each command after 5 seconds brought it to 25.
- **Obeying `Retry-After` made the agent give up too soon.** The provider said "1 second", so the agent used up all its
  tries in 6 seconds. Now that header can only make a wait longer.
- **Not every 429 means "try again".** The gateway also sends 429 for a spent daily budget. Retrying that is useless, so
  it goes straight to a person.

**Check in yours:** count requests at the far end, not in your own code. Is it the number you expected?

## Limits

- One incident at a time. Many incidents hitting the same API together would add up, and nothing limits the total.
- During a Kubernetes storm the agent can't fix anything. It stops safely and says so.

`make storm` repeats this in about 90 seconds and costs nothing. The provider rows need agent-gateway installed next to
this project; without it they are skipped.
