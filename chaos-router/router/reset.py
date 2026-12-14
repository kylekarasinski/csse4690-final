from __future__ import annotations

import sys
from collections.abc import Callable, Sequence

# TCP flag bits (RFC 9293).
_SYN = 0x02
_RST = 0x04
_ACK = 0x10


def build_resets(raw_ip: bytes) -> list[bytes] | None:
	"""Build the two RST packets that end the connection a client segment belongs to.

	raw_ip is the client -> server segment the router is about to drop.
	Returns [RST to the server, RST to the client] as raw IP bytes, or None
	when the packet cannot be used (not TCP, a SYN, an RST, or no ACK yet).

	A receiver only accepts a RST whose sequence number is exactly the next
	one it expects (Linux ignores others, as a defence against forged resets).
	This segment carries both numbers:
	  - its own seq is what the server expects next, because the router
	    drops this segment instead of forwarding it;
	  - its ack is what the client expects next from the server. This holds
	    because the server sends no data on this connection (reports travel
	    on the management network), only ACKs.
	"""
	try:
		from scapy.layers.inet import IP, TCP
	except ImportError as exc:
		raise RuntimeError("Reset requires Scapy; install it with `pip install scapy`") from exc
	packet = IP(raw_ip)
	if TCP not in packet:
		return None
	segment = packet[TCP]
	flags = int(segment.flags)
	if flags & (_SYN | _RST) or not flags & _ACK:
		return None
	to_server = IP(src=packet.src, dst=packet.dst) / TCP(sport=segment.sport, dport=segment.dport, flags="R", seq=segment.seq)
	to_client = IP(src=packet.dst, dst=packet.src) / TCP(sport=segment.dport, dport=segment.sport, flags="R", seq=segment.ack)
	return [bytes(to_server), bytes(to_client)]


def send_raw(packets: Sequence[bytes]) -> None:
	"""Send raw IP packets from the router (needs root, which the router already has).

	Packets the router sends itself pass through the OUTPUT chain, not
	FORWARD, so the NFQUEUE rule never catches them.
	"""
	from scapy.layers.inet import IP
	from scapy.sendrecv import send

	for raw in packets:
		send(IP(raw), verbose=False)


Sender = Callable[[Sequence[bytes]], None]


def fire(packets: Sequence[bytes], sender: Sender = send_raw) -> bool:
	"""Send the RST packets; return False (and warn) if sending failed."""
	try:
		sender(packets)
	except (OSError, RuntimeError) as exc:
		print(f"reset: could not send RST packets: {exc}", file=sys.stderr, flush=True)
		return False
	return True
