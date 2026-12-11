# Chaos Router
 
The primary router is an IPv4 Layer-3 forwarder using Linux NFQUEUE. `router/chaos.py`
owns packet verdicts and logging; `router/effects.py` contains Kyle's per-packet
loss, delay, and jitter decision function. [old/backup/mim.py](../old/backup/mim.py)
is the UDP proxy fallback, not the primary router.
 
## Local namespace test
 
On CachyOS/Arch, install `iproute2`, `iptables`, and `iputils`, then install
`NetfilterQueue` in the project virtual environment. From this directory run:
 
```bash
sudo ./scripts/test_namespaces.sh
```
 
The test creates isolated client, router, and server network namespaces, sends
three pings through NFQUEUE, changes the live loss setting over the TCP control
port, verifies the next ping is dropped, checks the router log and counter, then
removes the namespaces. It requires root privileges but does not change the
host's network interfaces or firewall rules.
 
Run the unit tests without root:
 
```bash
.venv/bin/python -m unittest -v test_chaos.py
```
 
## Run on a router VM
 
Configure the data interfaces and routes as described in
[`../Chaos Router Project Plan.md`](../Chaos%20Router%20Project%20Plan.md), then
install the forwarding rule and start the queue program:
 
```bash
sudo ./scripts/setup_router.sh
sudo .venv/bin/python chaos.py --log /tmp/chaos-router.jsonl
```
 
The process accepts control commands over TCP port 9003 by default. For example:
 
```bash
printf '%s\n' '{"cmd":"loss","value":20}' | nc ROUTER_MGMT_IP 9003
printf '%s\n' '{"cmd":"stats"}' | nc ROUTER_MGMT_IP 9003
```
 
The `loss` command takes a percentage; `delay` and `jitter` values are
milliseconds. The older `{"cmd":"set","loss":0.2}` form is also accepted for
compatibility with the UDP proxy control client. `SIGINT`/`SIGTERM` stop the
queue cleanly and release packets waiting on a delay timer.
 
This implementation covers passthrough, packet counting/logging, and the
existing loss/delay/jitter effects. Interception, packet editing, TCP sequence
rewriting, and `--resize` remain later milestones.
 
## Test apps and analysis
 
`apps/server.py` (vm2) receives UDP on 5000 and TCP on 5001, checks each message's
SHA-256, logs it, and pushes `GOOD`/`BAD` reports to the client on TCP 5002 (bind
that to the management address with `--report-host`). `apps/client.py` (vm1) sends
numbered, timestamped, hashed messages and prints the report for each one, or
`NO REPORT` after `--timeout` seconds, then asks the server for a run summary.
 
```bash
# vm2
python apps/server.py --report-host 10.0.9.3 --log logs/server.jsonl
# vm1
python apps/client.py --proto udp --server 10.0.2.2 --report-server 10.0.9.3 --label loss=10 --log logs/client.jsonl
python apps/client.py --proto tcp --server 10.0.2.2 --report-server 10.0.9.3 --label loss=10 --log logs/client.jsonl
```
 
The router log now records each packet's protocol, ports, TCP flags and the
app's `run` and `seq` values, so the three logs can be joined:
 
```bash
python analysis/compare.py --client logs/client.jsonl --server logs/server.jsonl --router /tmp/chaos-router.jsonl --out results/
```
 
It writes `summary.csv`, `messages.csv`, `mismatches.csv` (three-way
disagreements) and UDP-versus-TCP graphs. Use `--label setting=value` on the
client to get sweep graphs.
 
Full sweep in namespaces (one shared clock, so one-way delay is valid):
 
```bash
sudo ./scripts/run_experiments.sh                                 # loss 0 5 10 20 30
sudo SETTING=delay VALUES="0 50 100 200" ./scripts/run_experiments.sh
```
 