# Test and Project Status

Date: 2026-12-11

## Current automated checks

| Check | Result | Notes |
|---|---|---|
| Project venv unit suite | PASS: 16 tests | Includes Scapy-backed UDP checksum editing and TCP resize/ACK tests. |
| System Python unit suite | PASS: 12 tests, 4 skipped | The skipped tests require Scapy, which is installed only in `.venv`. |
| Python compilation | PASS | `router`, `apps`, and `chaos.py` compile under the project venv. |
| Shell syntax | PASS | `test_namespaces.sh`, `setup_router.sh`, and `teardown.sh`. |
| Diff whitespace check | PASS | `git diff --check`. |
| Workspace diagnostics | PASS | No current editor diagnostics reported in the project. |

## Live namespace integration

The most recent successful live run recorded in the user-provided terminal output passed:

- Three ICMP pings crossed the namespace router.
- UDP: 3 sent, 3 received, 3 `GOOD`, 0 `BAD`, 0 missing.
- TCP: 3 sent, 3 received, 3 `GOOD`, 0 `BAD`, 0 missing.
- The live 100% loss control setting dropped the next ping.
- The router reported 20 contiguously numbered packets.

This confirms the namespace topology, forwarding, NFQUEUE verdict path, control update, and UDP/TCP apps cooperating for baseline traffic and loss. The harness started the router with `--resize` and queued both data directions.

The live test was not repeatable during this status run: `sudo -n ./scripts/test_namespaces.sh` stopped with “a password is required.” No namespaces were created by that attempt.

## Remaining verification gaps

- No live length-changing TCP edit was performed. Sequence offsets, retransmission replacement, and reverse ACK translation pass constructed Scapy packet tests, but need a real TCP flow test that checks the edited message and subsequent messages at the receiver.
- The namespace harness did not exercise interception/edit/release, delayed traffic, or actual TCP retransmission recovery end to end.
- Christopher's `analysis/compare.py`, three-view log joining, experiments, and graphs are not present in the workspace.
- Kyle's complete effect list and Cassius's dedicated control CLI are outside this report's completed test coverage; available router controls/tests do not demonstrate every planned effect or UI workflow.

## Commands to reproduce

From `chaos-router/`:

```bash
.venv/bin/python -m unittest -v test_chaos.py
python -m unittest -v test_chaos.py
.venv/bin/python -m compileall -q router apps chaos.py
bash -n scripts/test_namespaces.sh scripts/setup_router.sh scripts/teardown.sh
git diff --check
sudo ./scripts/test_namespaces.sh
```
