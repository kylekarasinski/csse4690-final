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

## Traffic Apps

Start the receiver on the server. Bind its report listener to the separate
management interface so reports bypass the data-path queue:

```bash
.venv/bin/python -m apps.server --data-host SERVER_DATA_IP --report-host SERVER_MGMT_IP
```

Send hashed UDP datagrams or newline-delimited TCP messages from the client:

```bash
.venv/bin/python -m apps.client --protocol udp --target SERVER_DATA_IP:9001 --report CLIENT_OR_SERVER_MGMT_IP:9002
.venv/bin/python -m apps.client --protocol tcp --target SERVER_DATA_IP:9001 --report CLIENT_OR_SERVER_MGMT_IP:9002
```

The test receiver verifies each body hash and reports `GOOD`, `BAD`, or `NO REPORT`
for every sent sequence over the report socket. The namespace test wires a direct
client/server management veth to keep that channel out of NFQUEUE.
