# Chaos Router: CLI demo commands

A demo you can type in order at the `chaos>` prompt. Every command here is one
the control CLI (`control/control_cli.py`) supports; `help` lists them all.

## Start

On one machine (builds vm1, router and vm2 as network namespaces):

```bash
sudo ./scripts/live_demo.sh
```

UDP data goes to port 5000, TCP data to port 5001, 5 messages a second each.
Watch the effects in two other terminals:

```bash
tail -f logs/live/udp.out
tail -f logs/live/tcp.out
```

or in the control panel at <http://127.0.0.1:8080>.

## 1. Check the link and the baseline

```
ping
stats
results
```

Expect every message on both streams to be GOOD.

## 2. UDP drops: lost for good

```
filter proto=udp port=5000
drop 5
results
```

Expect exactly 5 NO REPORT on UDP. They are never re-sent.

## 3. TCP drops: re-sent, nothing lost

```
filter proto=tcp port=5001
drop 5
results
```

Expect TCP to stay all GOOD: nothing is lost, because TCP sends the missing
data again. The cost shows in `results`: the TCP row has `dropped 5`, a
`re-sent` count above 0, and a `worst ms` of several hundred milliseconds,
while the UDP row stays at a few milliseconds.

## 4. Random loss, UDP vs TCP

```
filter clear
loss 20
results
pass
```

Expect about 20% of UDP to be NO REPORT. TCP loses nothing but arrives later.

## 5. Delay and jitter

```
delay 1000
jitter 500
results
pass
```

Expect travel time to rise to about 1–1.5 s, with arrivals spread out.

## 6. Reordering

```
filter proto=udp port=5000
reorder 30
reorder_gap 3
pass
```

Expect UDP messages to arrive out of order.

## 7. Intercept, inspect, edit, release

```
filter proto=udp port=5000
intercept
list
show 1
edit 1 EDITED BY ROUTER
release 1
drop #2
release all
pass
```

- Held packets stop arriving until you release them.
- The edited packet comes back BAD.
- Packet #2 is thrown away, so it comes back NO REPORT.
- `show 1` needs the router freshly started so the first held packet is #1.
  Otherwise use the numbers `list` shows.

## 8. Corruption the checksum can't catch, vs corruption it can

```
filter proto=udp port=5000
corrupt flip 30
corrupt flip-bad 30
filter proto=tcp port=5001
corrupt flip 30
corrupt flip-bad 30
pass
```

| Command | UDP | TCP |
|---|---|---|
| `corrupt flip 30` | some BAD (the checksum is fixed up) | some BAD |
| `corrupt flip-bad 30` | some NO REPORT (the OS discards them) | all GOOD (re-sent) |

A targeted change, where both texts must be the same length:

```
corrupt rewrite msg MSG 100
```

## 9. Freeze, then let everything through

```
filter clear
stall 3
```

Expect both streams to stop for 3 s, then catch up with nothing lost.

## 10. Speed limit

```
bandwidth 8
bandwidth 0
```

At 8 kbit/s, messages queue up and arrive late, and some are lost if the queue
overflows. `bandwidth 0` removes the limit.

## 11. Cut the TCP connection

```
filter proto=tcp port=5001
reset
```

Expect both ends to show "Connection reset by peer". In `live_demo.sh`, TCP
reconnects by itself about 10 s later.

## 12. Wrap up

```
filter clear
pass
results
logs
```

`results` gives the final counts per stream and the router counters. `logs`
lists every log file and the `analysis/compare.py` command for the full analysis.

## Handy extras

| Command | What it does |
|---|---|
| `help` / `help corrupt` | all commands, or one in detail |
| `watch` | live stats dashboard (Ctrl-C to return) |
| `status` | control link and health-check state |
| `raw on` | show the exact JSON sent and received |
| `drop 5s` | drop everything for 5 seconds |
| `exit` | leave the CLI; the router keeps running |
| `quit` | stop the router (asks first) |

## Notes

- `pass` between steps resets every effect.
- The `filter` you set stays in place until you change it or run `filter clear`.
- The presenter's version of the demo pauses at each step until you press Enter:

  ```bash
  sudo ./scripts/live_demo.sh --script control/demo_script.txt --keep-going
  ```

- On the three VMs, start the router with `--control-host 10.0.9.1` and run the
  CLI from the control machine with `python control/control_cli.py --host 10.0.9.1`.
