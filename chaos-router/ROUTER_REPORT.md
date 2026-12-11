# Router Implementation

## Design and topology

The router is a Linux IPv4 forwarder. Client-to-server packets traverse the
kernel `FORWARD` chain and an NFQUEUE rule before the Python callback chooses a
verdict. The namespace test creates three isolated namespaces with client
`10.0.1.2`, router interfaces `10.0.1.1` and `10.0.2.1`, and server
`10.0.2.2`. It enables IPv4 forwarding, installs a queue-bypass NFQUEUE rule,
and checks baseline reachability before changing the live effect over the
control socket. `scripts/setup_router.sh` provides the corresponding forwarding
and queue-rule setup for a configured router VM; interface addresses and host
routes remain specific to the VM environment.

## Packet processing and control

`router/chaos.py` binds the NFQUEUE, counts packets, and applies the current
policy without sleeping in the queue callback. Delay uses a timer worker that
retains queued packets and accepts them when due. `router/effects.py` supplies
the per-packet loss, delay, and plan-aligned 0-to-N ms jitter decision function.
`RouterState` protects settings, filters, counters, held packet IDs, and drop
budgets with a lock; held packets are capped and overflow passes through.

The TCP control server accepts newline-delimited JSON on port 9003. It supports
pass, loss, delay, jitter, filters, deterministic count/time drops, intercept,
list, show, UDP/TCP edit, individual or bulk release, held-packet drop, stats,
ping, and quit. Packet logs are JSONL records with UTC timestamps, verdict/action,
packet length, and the sequence number assigned by the router. A clean quit
returns the router to pass mode and releases retained packets.

The control service binds to loopback by default because commands are not
authenticated. Remote operation requires explicitly binding to a trusted
management address. Test applications send numbered, timestamped UDP datagrams
or TCP lines with SHA-256 body hashes; the receiver returns per-sequence
`GOOD`, `BAD`, or `NO REPORT` results over a separate management link.

TCP resize mode tracks each flow from its initial SYN, applies cumulative
sequence offsets after length-changing edits, substitutes the replacement on
exact retransmissions, and maps reverse ACKs back to the original sequence
space. It rejects partial overlap with edited segments and requires SACK and
TCP timestamps disabled on both endpoints. The setup script can queue both
directions when `BIDIRECTIONAL=1` is set.

## Verification

The unit suite covers pass/drop/delay decisions, counters, log output, the
control server, held-packet listing and verdicts, quit cleanup, bounded holds,
filtered drops, real local UDP/TCP app exchanges, UDP checksum changes, and
constructed TCP growth/shrink, retransmission, sequence and ACK rewriting. Run
it from this directory with:

```bash
python -m unittest -v test_chaos.py
```

The namespace integration test exercises actual forwarding and the live
control socket. It requires root, `iproute2`, `iptables`, `ping`, the
NetfilterQueue binding, and the libraries in `requirements.txt`.

The recorded live namespace run passed: three pings reached the server; the UDP
and TCP clients each received `GOOD` reports for all 3 messages; the live
100-percent loss setting dropped the next ping; and the router log contained
20 contiguously numbered packets. This confirms namespace forwarding, both app
protocols, the management report path, live control, loss verdicts, and packet
counting working together.

## Remaining limitations

The namespace run enabled resize mode and queued both data directions, but did
not perform a length-changing TCP edit. Resize rewriting has passed constructed
Scapy packet tests, but still needs a live TCP test that grows or shrinks a
message, observes `BAD` for the edited message, `GOOD` for following messages,
and confirms the connection remains established. VM topology remains a
separate environment-specific confirmation.