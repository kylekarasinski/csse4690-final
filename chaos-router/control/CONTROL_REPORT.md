# Control Interface (technical report section)

Owner: Cassius Williams. Files: `control/control_cli.py`, `control/demo_script.txt`, `test_control_cli.py`.

## Purpose

The control interface is a separate program on the management network (10.0.9.0/24). It lets an operator change the router's behaviour while traffic flows, confirms each change, shows live router statistics, and warns when the router stops responding. Because it is a different process on a different machine from the router, every setting change in the demo visibly arrives over the network and is acknowledged by the router, and the control traffic is never subject to the chaos it controls.

## Design decisions

| Decision | Choice | Reason |
| --- | --- | --- |
| Transport | TCP, newline-delimited JSON, one reply line per command | Reliable, so an acknowledgment means the router really received and applied the command. Matches `router/control.py`. |
| Address | Router `10.0.9.1`, port `9003`; control machine `10.0.9.4` | Management network from plan section 4. The router must be started with `--control-host 10.0.9.1`; its default is loopback only. |
| Dependencies | Python 3 standard library only | The single file can be copied to the control machine with no installs. |
| Acknowledgment | Every command prints `ACK` or `REJECTED`, the router's answer, a timestamp and the round-trip time | The team needs to know exactly when conditions changed. |
| Health check | A background thread pings every 5 s on its own connection | A slow command never hides a dead router, and pings continue while the operator types. |
| No silent retries | A failed command is reported as "may or may not have been applied" and is not re-sent | Re-sending `release` or `drop` could act twice. The next command reconnects automatically. |
| `quit` guarded | Asks for confirmation (`--yes` to skip); `exit` leaves only the CLI | An accidental `quit` would end the demo. |
| Router-agnostic | The CLI does not hard-code which effects the router has | The router's effects are still being built; see "Adding router commands". |

## Commands

Typed commands are validated before sending, so typos never reach the router.

| Typed | JSON sent |
| --- | --- |
| `pass` | `{"cmd":"pass"}` |
| `loss 20` | `{"cmd":"loss","value":20}` (percent, 0 to 100) |
| `delay 100`, `jitter 30` | `{"cmd":"delay","value":100}` (ms) |
| `drop 5` / `drop 2s` / `drop #3` | `{"cmd":"drop","value":5}` / `"2s"` / `{"cmd":"drop","id":3}` |
| `reorder percent`, `reorder_gap n` | `{"cmd":"reorder","value":percent}`, `{"cmd":"reorder_gap","value":n}` |
| `corrupt flip\|flip-bad [percent]`, `corrupt rewrite old new [percent]` | `{"cmd":"corrupt","mode":"flip","value":percent}` and so on (percent defaults to 100) |
| `bandwidth kbps` (0 = no cap), `stall s`, `reset` | `{"cmd":"bandwidth","value":kbps}` and so on |
| `intercept`, `list`, `show 3`, `release 3`, `release all` | `{"cmd":"intercept"}`, `{"cmd":"release","id":"all"}` and so on |
| `edit 3 text`, `edit 3 hex:6869` | `{"cmd":"edit","id":3,"payload":"text"}` |
| `filter proto=udp port=5000`, `filter clear` | `{"cmd":"filter","proto":"udp","port":5000}` |
| `stats`, `ping`, `quit` | `{"cmd":"stats"}` and so on |

The router's `router/control.py` currently implements every command above except `reset`. The router answers it with `unknown command`, and the CLI reports that the router build does not implement it yet.

## Adding router commands (as the router grows)

1. **No code:** in the shell, `send <cmd> key=value ...` sends exactly `{"cmd":"<cmd>", key: value}` and prints whatever the router answers, for example `send reorder value=3`. `json {...}` sends a raw object. Use this to test a new router effect the moment it exists.
2. **One line of code:** add a line to the `COMMANDS` table in `control_cli.py`, for example `value_cmd("bandwidth", "<kbps>", "limit forwarding rate", "kbps", positive=True)`. The command then gets validation, help text and tab completion.

Acknowledgments and the stats display print whatever fields the router returns, so new settings and counters appear without changing the CLI.

## Live statistics and health checks

- `watch [seconds]` (or `--watch` in its own terminal) shows mode, settings, all counters, the number of held packets and per-second rates, refreshed every second.
- `--stats-interval N` prints a one-line counter summary every N seconds inside the shell.
- The health check pings every 5 s (`--ping-interval`). After 2 consecutive misses (`--fail-after`) it prints `ROUTER NOT RESPONDING` once, and `router is back UP` when pings succeed again, which also resets the command connection. `status` shows the current health.

## Error handling

| Situation | What the operator sees |
| --- | --- |
| Nothing listening (router not started, or bound to loopback) | "connection refused ... was it started with --control-host?" |
| Host or route unreachable | Points at the management NIC (10.0.9.4/24), cable or VM network |
| Router accepts but never answers | "no reply within 3 s" instead of hanging |
| Router crashes or restarts mid-session | "router closed the connection"; the next command reconnects |
| Malformed command | `error:` message; nothing is sent |
| Router rejects a command | `REJECTED ... router says: <reason>` |

One-shot and script modes exit with 0 (acknowledged), 1 (rejected or bad command) or 2 (router unreachable); a script stops at a dead link.

## Verification

`test_control_cli.py` has 17 tests, many run end to end against the real `ControlServer`: command parsing and validation, `send`/`json` passthrough, acknowledgments changing real router state, refused and silent-router errors, a dropped connection and reconnection, health-check outage and recovery (flagged once, not on every ping), live stats with rate, script execution, exit codes, `quit` confirmation, and a check that every command in the demo script parses. All pass, and the existing 16 router tests still pass (4 skipped without Scapy).

Not yet verified: use over the real management network between the VMs, and use while the data path carries live traffic. Commands for effects the router does not implement yet cannot be demonstrated until it does.

## Demo procedure

1. Router: `sudo .venv/bin/python chaos.py --control-host 10.0.9.1 --log /tmp/chaos-router.jsonl`.
2. Terminal A on the control machine: `python control/control_cli.py --host 10.0.9.1 --watch`.
3. Terminal B: `python control/control_cli.py --host 10.0.9.1`, then enter every command by hand, or run `--script control/demo_script.txt` (plan section 11, steps 2 to 6, with pauses to point at vm1's report, vm2's log and the router log). In the script, replace the packet id in `show 1` / `edit 1` / `release 1` with a real id from `list`.
4. After each step, show the three views side by side.

## Limitations

The control socket is unauthenticated, so it must stay on the trusted management network. Statistics are counters only; delay and jitter measurements come from the logs and `compare.py`. There is no GUI; the CLI covers every command the router accepts.
