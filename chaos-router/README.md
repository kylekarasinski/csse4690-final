# Chaos Router

The primary router is an IPv4 Layer-3 forwarder using Linux NFQUEUE. `router/chaos.py`
owns packet verdicts and logging; `router/effects.py` contains Kyle's per-packet
loss, delay, and jitter decision function. [old/backup/mim.py](../old/backup/mim.py)
is the UDP proxy fallback, not the primary router.

## Local namespace test

On CachyOS/Arch, install `iproute2`, `iptables`, and `iputils`, then install
`NetfilterQueue` in the project virtual environment. From this directory run:

```bash
sudo pacman -S --needed iproute2 iptables iputils libnetfilter_queue
python -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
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
sudo .venv/bin/python chaos.py --control-host ROUTER_MGMT_IP --log /tmp/chaos-router.jsonl
```

The control server binds to loopback by default. Set `--control-host` to the
router's trusted management address for remote control; do not expose this
unauthenticated command socket to an untrusted network. For TCP resize, configure
both queue directions with `BIDIRECTIONAL=1` for setup and teardown, disable TCP
SACK and timestamps on both endpoints, and start with `--resize`:

```bash
sudo BIDIRECTIONAL=1 ./scripts/setup_router.sh
sudo .venv/bin/python chaos.py --control-host ROUTER_MGMT_IP --resize --log /tmp/chaos-router.jsonl
```

The process accepts control commands over TCP port 9003 by default. For example:

```bash
printf '%s\n' '{"cmd":"loss","value":20}' | nc ROUTER_MGMT_IP 9003
printf '%s\n' '{"cmd":"stats"}' | nc ROUTER_MGMT_IP 9003
```

The control socket accepts newline-delimited JSON. `loss` takes a percentage;
`delay` and `jitter` values are milliseconds. `{"cmd":"set","loss":0.2}` is
also accepted for compatibility with the UDP proxy control client. Example
commands for interception and editing:

```json
{"cmd":"filter","proto":"udp","port":5000}
{"cmd":"intercept"}
{"cmd":"list"}
{"cmd":"show","id":1}
{"cmd":"edit","id":1,"payload":"replacement message"}
{"cmd":"release","id":1}
{"cmd":"drop","id":2}
{"cmd":"release","id":"all"}
{"cmd":"quit"}
```

`drop` also accepts `{"cmd":"drop","value":5}` or
`{"cmd":"drop","value":"2s"}` to drop matching packets by count or time.
An empty `filter` command clears the current filter. Filters apply to effects
and interception. UDP payload editing supports fixed or changed length. TCP
payload edits use the same commands; length-changing edits require `--resize`,
the initial SYN to have been observed, and non-overlapping segments in sequence
order. Exact retransmissions get the recorded replacement. Resize rejects
connections that negotiated SACK or timestamps; disable both on each endpoint.
Use `--checksum break` to make the edited transport checksum invalid, or the
default `fix` to recompute it. Held packets are capped at 256 by default;
`--max-held-packets` changes the cap. Over-limit packets pass through.
`pass` restores pass mode and releases held packets; `quit` also stops the
router. `SIGINT`/`SIGTERM` release held and delayed packets.

Effect commands (percentages are 0 to 100; all apply only to packets that
match the current filter):

```json
{"cmd":"reorder","value":20}
{"cmd":"reorder_gap","value":3}
{"cmd":"corrupt","mode":"flip","value":10}
{"cmd":"corrupt","mode":"flip-bad","value":10}
{"cmd":"corrupt","mode":"rewrite","old":"cat","new":"dog","value":50}
{"cmd":"stall","value":2}
{"cmd":"bandwidth","value":64}
{"cmd":"reset"}
```

`reorder` holds back that share of packets until `reorder_gap` later ones pass.
`corrupt flip` changes bits and recomputes the checksum, so the app sees wrong
data; `flip-bad` leaves the checksum wrong, so the receiving OS discards the
packet. `rewrite` swaps same-length text. `stall` holds every matching packet
for N seconds, then releases them in order. `bandwidth` caps the rate in kbps
(0 removes the cap). `reset` is one-shot: the next matching TCP packet is
dropped and the router sends an RST to both ends, built from that packet's
sequence and acknowledgment numbers, so the connection ends at once.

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

The namespace test wires a direct client/server management veth to keep the
report channel out of NFQUEUE.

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

## Control panel (GUI) and one-machine live demo

`scripts/live_demo.sh` runs the whole system on one computer: it builds vm1,
the router and vm2 as network namespaces, starts the router, the vm2 server and
a steady UDP and TCP stream, and serves a point-and-click control panel.

    sudo ./scripts/live_demo.sh --gui    # control panel only; opens http://127.0.0.1:8080
    sudo ./scripts/live_demo.sh          # control panel plus the control CLI shell

The panel (`gui/`) needs no installs. It shows, in plain language, how many
messages on each stream arrived intact, arrived damaged or never arrived, with
travel time, and has a button for every effect. Every button sends the same
command the CLI would, through the CLI's own parser. In the CLI, `results`
prints the same statistics and `logs` lists where this run's logs are
(`logs/live/` by default). On the VMs, run the panel on the control machine
with `python gui/gui_server.py --router 10.0.9.1 --logs <folder with the logs>`.
