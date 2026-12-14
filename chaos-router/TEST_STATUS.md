# Test and Project Status

Date: 2026-12-13. Branch `integrate-all`: router, Kyle's effects, Christopher's apps and analysis, Cassius's control CLI.

## Automated checks

| Check | Result | Notes |
|---|---|---|
| `test_chaos.py` (project venv) | PASS: 31 tests | Router passthrough, loss/delay/jitter/drop, intercept/edit/release, logging, shutdown; reorder, stall, corruption and bandwidth effects; Scapy UDP checksum editing and TCP resize/ACK rewriting; app field names (`run`, `verdict`, `recv_at`, summary `received_good`, `loss_pct`, `jitter_ms`). |
| `test_control_cli.py` (project venv) | PASS: 17 tests | Command parsing and validation, every command against the real `ControlServer`, health checks, reconnects, scripts, exit codes, demo script parses. |
| `control/test_control_cli.py` | PASS: 17 tests | Same tests as above, run from the `control` package. |
| System Python, all three suites | PASS: 59 run, 6 skipped | The skipped tests need Scapy, which is installed only in `.venv`. |
| Python compilation | PASS | `control`, `router`, `apps`, `analysis`, `chaos.py`, `old/backup`. |
| Shell syntax | PASS | All four scripts in `scripts/`; all are executable. |
| Apps on localhost | PASS | Christopher's server and client, 100 messages each: UDP and TCP 100 `GOOD`, 0 `BAD`, 0 `NO REPORT`. `compare.py` finds 0 three-way mismatches. |
| Control CLI against `ControlServer` | PASS | `ping`, `loss`, `delay`, `jitter`, `reorder`, `reorder_gap`, `corrupt flip`, `corrupt rewrite`, `stall`, `bandwidth`, `drop`, `intercept`, `list`, `release all`, `stats`, `pass` acknowledged. `reset` is rejected: the router does not implement it. |
| `control/demo_script.txt` dry run | PASS | Every line is accepted by the router's control server. Without traffic, `show 1`, `edit 1` and `release 1` are rejected (no held packet), as expected. |

## Live namespace runs (need sudo)

`sudo ./scripts/test_namespaces.sh` passed on the `Elijah` branch with Christopher's apps: pings crossed the router, UDP and TCP each 3 `GOOD` with matching server summaries, and the live 100% loss setting dropped the next ping. It has not been re-run since Kyle's effects and Cassius's CLI were merged into `integrate-all`.

`sudo ./scripts/run_experiments.sh` sweeps, 200 messages per run at 20/s, results committed under `results/`:

| Sweep | UDP | TCP | Three-way mismatches |
|---|---|---|---|
| `20261213-195907-loss` (0, 5, 10, 20, 30%) | Measured loss 0, 5, 8, 25.5, 35%; every lost message is a `NO REPORT` | 0% loss at every setting; mean delay rises from 2.3 ms to 308 ms (p95 1290 ms at 30%) from retransmissions | 0 |
| `20261213-200258-reorder` (0, 10, 30%) | 10.5% and 34.5% of messages reordered, none lost | 0 reordered at the app (TCP reassembles in order); mean delay 35 ms and 86 ms | 0 |
| `20261213-200123-corrupt` (0, 5, 10, 20%) | `BAD` 6, 21, 28 | `BAD` 7, 18, 44 | 6 (see below) |

The 6 corruption mismatches are a measurement artifact, not a router fault. The router log shows each packet as `"action": "passed", "corrupt": "flip"`, so it was forwarded with a bit flipped. The flip landed in the message's `run` or `seq` text, so the server could not attribute the damaged copy and `compare.py` reports "router forwarded it but server never received it". `compare.py` should count a corrupted packet with an unattributed `BAD` copy as expected.

## Remaining verification gaps

- `test_namespaces.sh` has not been re-run on `integrate-all`.
- Sweeps not yet run: delay, jitter, bandwidth, stall, drop.
- No live length-changing TCP edit (`--resize`, milestone 8b). Sequence offsets, retransmission replacement and reverse ACK translation pass constructed Scapy packet tests only.
- Not exercised live by a script: UDP intercept/edit/release (milestones 5 and 6), TCP intercept stall and retransmissions in tcpdump (milestone 7), TCP `flip-bad` retransmission (milestone 8). The demo script covers all of these, so a rehearsal verifies them.
- `reset` (TCP RST injection) is not implemented in the router.
- Everything has run in namespaces only, not on separate VMs.

## Commands to reproduce

From `chaos-router/`:

```bash
.venv/bin/python -m unittest -v test_chaos.py test_control_cli.py control.test_control_cli
python -m unittest test_chaos.py test_control_cli.py control.test_control_cli
bash -n scripts/*.sh
git diff --check
sudo ./scripts/test_namespaces.sh
sudo ./scripts/run_experiments.sh
sudo SETTING=delay VALUES="0 50 100 200" ./scripts/run_experiments.sh
```
