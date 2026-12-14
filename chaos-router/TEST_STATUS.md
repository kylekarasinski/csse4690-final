# Test and Project Status

Date: 2026-12-13. Branch `integrate-all`: router, Kyle's effects, Christopher's apps and analysis, Cassius's control CLI.

## Automated checks

| Check | Result | Notes |
|---|---|---|
| `test_chaos.py` (project venv) | PASS: 34 tests | Router passthrough, loss/delay/jitter/drop, intercept/edit/release, logging, shutdown; reorder, stall, corruption, bandwidth and reset effects (RST fields, checksums, filter, one-shot); Scapy UDP checksum editing and TCP resize/ACK rewriting; app field names (`run`, `verdict`, `recv_at`, summary `received_good`, `loss_pct`, `jitter_ms`). |
| `test_control_cli.py` (project venv) | PASS: 17 tests | Command parsing and validation, every command against the real `ControlServer`, health checks, reconnects, scripts, exit codes, demo script parses. |
| `control/test_control_cli.py` | PASS: 17 tests | Same tests as above, run from the `control` package. |
| `test_compare.py` | PASS: 7 tests | Copies with a garbled run id go to the run in progress; copies with a damaged seq are matched by send time; late reports and forwarded packets that never arrive are still mismatches. |
| System Python, all four suites | PASS: 67 run, 8 skipped | The skipped tests need Scapy, which is installed only in `.venv`. |
| Python compilation | PASS | `control`, `router`, `apps`, `analysis`, `chaos.py`, `old/backup`. |
| Shell syntax | PASS | All four scripts in `scripts/`; all are executable. |
| Apps on localhost | PASS | Christopher's server and client, 100 messages each: UDP and TCP 100 `GOOD`, 0 `BAD`, 0 `NO REPORT`. `compare.py` finds 0 three-way mismatches. |
| Control CLI against `ControlServer` | PASS | `ping`, `loss`, `delay`, `jitter`, `reorder`, `reorder_gap`, `corrupt flip`, `corrupt rewrite`, `stall`, `bandwidth`, `reset`, `drop`, `intercept`, `list`, `release all`, `stats`, `pass` acknowledged. |
| `control/demo_script.txt` dry run | PASS | Every line is accepted by the router's control server. Without traffic, `show 1`, `edit 1` and `release 1` are rejected (no held packet), as expected. |

## Live namespace runs (need sudo)

`./scripts/test_namespaces.sh` passes on `integrate-all` with the reset effect: pings crossed the router, UDP and TCP each 3 `GOOD` with matching server summaries, the live 100% loss setting dropped the next ping, and the router counted 22 contiguous packets. It needs root; without sudo it also runs in an unprivileged user namespace:

```bash
unshare -rnm --propagation private bash -c 'mount -t tmpfs none /run && mkdir -p /run/netns && ./scripts/test_namespaces.sh'
```

Live `reset`, same topology: Christopher's TCP client streamed 10 messages/s through the router; Cassius's CLI sent `reset` after seq 20. The router logged one `reset` (seq 21, `rst_sent: 2`), the client failed with `Connection reset by peer`, and the server logged `tcp_error: Connection reset by peer`.

`sudo ./scripts/run_experiments.sh` sweeps, 200 messages per run at 20/s, results committed under `results/`:

| Sweep | UDP | TCP | Three-way mismatches |
|---|---|---|---|
| `20261213-195907-loss` (0, 5, 10, 20, 30%) | Measured loss 0, 5, 8, 25.5, 35%; every lost message is a `NO REPORT` | 0% loss at every setting; mean delay rises from 2.3 ms to 308 ms (p95 1290 ms at 30%) from retransmissions | 0 |
| `20261213-200258-reorder` (0, 10, 30%) | 10.5% and 34.5% of messages reordered, none lost | 0 reordered at the app (TCP reassembles in order); mean delay 35 ms and 86 ms | 0 |
| `20261213-200123-corrupt` (0, 5, 10, 20%) | `BAD` 6, 21, 28 | `BAD` 7, 18, 44 | 0 (6 before the fix below) |

The corruption sweep first showed 6 mismatches, a measurement artifact rather than a router fault: the flip landed in the `"seq"` key itself (`"sdq"`, `"seq*`), so the server logged no seq, or a wrong one, and its report could not name the message. `compare.py` now identifies each damaged copy by the `sent_at` value in its raw text, which is unique per message. Re-running `compare.py` on all eight committed sweeps gives 0 mismatches.

## Remaining verification gaps

- Sweeps not yet run: delay, jitter, bandwidth, stall, drop.
- No live length-changing TCP edit (`--resize`, milestone 8b). Sequence offsets, retransmission replacement and reverse ACK translation pass constructed Scapy packet tests only.
- Not exercised live by a script: UDP intercept/edit/release (milestones 5 and 6), TCP intercept stall and retransmissions in tcpdump (milestone 7), TCP `flip-bad` retransmission (milestone 8). The demo script covers all of these, so a rehearsal verifies them.
- Everything has run in namespaces only, not on separate VMs.

## Commands to reproduce

From `chaos-router/`:

```bash
.venv/bin/python -m unittest -v test_chaos.py test_control_cli.py control.test_control_cli test_compare.py
python -m unittest test_chaos.py test_control_cli.py control.test_control_cli test_compare.py
bash -n scripts/*.sh
git diff --check
sudo ./scripts/test_namespaces.sh
sudo ./scripts/run_experiments.sh
sudo SETTING=delay VALUES="0 50 100 200" ./scripts/run_experiments.sh
```
