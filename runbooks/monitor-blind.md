# IncidentMonitorBlind

**Meaning:** the incident monitor is down or can't read Temporal. No other incident alert can fire, so treat open
incidents as unwatched. The incidents themselves are not affected.

## Check

```
curl -s http://127.0.0.1:9464/metrics | grep last_success
temporal operator cluster health --address 127.0.0.1:7233
```

| Result | Cause | Do |
|---|---|---|
| `curl` prints nothing | The monitor is not running | `make monitor` |
| Health fails | Temporal is down | `make temporal`. It keeps its data in `var/temporal.db` |
| Both work | Prometheus can't reach the monitor | Look at http://127.0.0.1:9091/targets |

Then run `make incidents`, because something may have gone wrong unseen.

## It is over when

The alert clears, about 10 seconds after the monitor reads Temporal again. The monitor counts only incidents that close
while it runs, so those that closed in between are missing from the success rate.
