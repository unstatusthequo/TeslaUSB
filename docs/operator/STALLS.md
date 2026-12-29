# Diagnose a stalled service

Open **Settings → System Health → Service Progress**. Every 30 seconds the
dashboard service checks web requests, local archiving and video indexing.
Each entry shows the state, when it began in UTC and the reason. A clock
correction can change the displayed time. It cannot trigger a stall.

If Settings won't open, run this from the TeslaUSB installation directory on the Pi.

```sh
python3 scripts/web/helpers/progress_status.py
```

The command reads `/run/teslausb/progress.json` without sudo, even when the
web server cannot answer. Local users can read the service states and times.
The file contains no recording paths or vehicle details.
Exit codes are 0 for normal operation or a planned hold, 1 for a warning,
2 for action needed or silence, and 3 for unavailable data or shutdown.

- **Starting** allows five minutes after startup or a counter reset. Archive
  startup recovery also appears here.
- **Idle** means no work is visible. **OK** means work is within the limits below.
- **Paused** means a switch, unavailable source (including Edit Mode), high
  load, disk pressure, space reserve or another task is delaying work.
  A pause flag left set after a switch has its own deadline.
- **Degraded** is a warning. **Action needed** means the second limit was
  reached or an archive or indexing worker stopped with work waiting.
- **Recovering** means the stall cleared. **Recovered** appears after two
  minutes of continued progress or idle time and stays visible for an hour
  during normal operation. A monitor gap also shows as recovered when sampling
  resumes or the service restarts without a shutdown marker on the same boot.

| Condition | Degraded | Action needed |
| --- | ---: | ---: |
| All four handlers busy without a completion | 1 min | 5 min |
| Oldest web handler still running | 5 min | 15 min |
| Archive backlog without byte or item progress | 10 min | 20 min |
| Archive holding the shared task slot without progress | 3 min | 10 min |
| Archive startup recovery still pending or running | 10 min | 20 min |
| Archive startup recovery blocked | Immediately | 10 min |
| Index backlog without a processed item | 10 min | 30 min |
| One active indexing claim | 5 min | 30 min |
| Worker pause flag without a switch | 15 min | 60 min |

Operation timers restart after a planned hold. Video streaming after the
handler returns is outside the timer. Queue observations can lag. The Local
Archive watchdog follows Service Progress, so waiting in Edit Mode with
queued clips no longer counts as a stall. It still reports a stopped worker
with pending clips and low disk space separately.

If you run [private alerts](ALERTS.md), each component sends one `service`
alert per incident when it reaches `action_needed` after startup grace.
A stopped worker appears immediately in System Health. Alerts wait until
the five-minute grace period ends. Check Service Progress to identify the
component. Holds and warnings pause retries without resetting their timing.
If the monitor falls silent or its file is corrupt, previously queued alerts
can still arrive. Recovery clears pending delivery
without sending a second notification.

**Monitor silent** means the last running snapshot is more than three minutes
old on this boot. **Stopping** marks shutdown. **Progress unavailable** means
the file is missing, unreadable, invalid or from another boot. Treat current
progress as unknown in all three cases.

For a persistent warning, compare two readings a minute apart. Check USB mode,
available space and the reported hold. Save the Settings troubleshooting
download if available. Otherwise inspect the local journal with
`sudo journalctl -u gadget_web.service -n 100 --no-pager`. Keep logs private.
If the condition persists, preserve the recordings and report the component,
time and reason. Avoid restarting services, switching modes or disconnecting
USB while the car may be writing.

The monitor takes no recovery action. Check Recording Status separately
to determine whether the car is recording.
