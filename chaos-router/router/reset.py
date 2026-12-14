"""TCP reset effect: end a connection by sending an RST to each end.

The control command {"cmd": "reset"} arms a one-shot reset. The next matching
TCP packet (vm1 to vm2) is dropped, and its own sequence and acknowledgment
numbers give the values each end expects next:

    to vm2: src=vm1, dst=vm2, seq = the dropped packet's seq
    to vm1: src=vm2, dst=vm1, seq = the dropped packet's ack

Linux accepts an RST only when its sequence number is exactly the next one it
expects (RFC 5961), which these are when the connection is in order.

The RSTs are sent from the router through a raw socket. Locally generated
packets go through the OUTPUT chain, not FORWARD, so they never re-enter the
queue.
"""
from __future__ import annotations

import socket
import threading
from typing import Any


def build_resets(raw: bytes) -> list[tuple[str, bytes]] | None:
	"""Return [(destination IP, IPv4 packet bytes)] for the RSTs, or None when raw is not resettable TCP."""
	try:
		from scapy.layers.inet import IP, TCP
	except ImportError as exc:
		raise RuntimeError("reset requires Scapy; install requirements.txt") from exc
	try:
		dissection = IP(raw)
	except Exception:  # noqa: BLE001 - Scapy raises many types on malformed input
		return None
	if TCP not in dissection:
		return None
	tcp = dissection[TCP]
	flags = int(tcp.flags)
	# Never answer an RST with an RST.
	if flags & 0x04:
		return None
	resets = [(dissection.dst, bytes(IP(src=dissection.src, dst=dissection.dst) / TCP(sport=tcp.sport, dport=tcp.dport, seq=tcp.seq, flags="R")))]
	# The ACK number is only meaningful when the ACK flag is set (not on a bare SYN).
	if flags & 0x10:
		resets.append((dissection.src, bytes(IP(src=dissection.dst, dst=dissection.src) / TCP(sport=tcp.dport, dport=tcp.sport, seq=tcp.ack, flags="R"))))
	return resets


class RawInjector:
	"""Sends complete IPv4 packets (header included) through a raw socket.

	The socket is opened on first use, so building a router without root
	privileges (for example in tests) does not fail until a reset is sent.
	"""

	def __init__(self) -> None:
		self._lock = threading.Lock()
		self._socket: socket.socket | None = None

	def send(self, destination: str, packet: bytes) -> None:
		with self._lock:
			if self._socket is None:
				# IPPROTO_RAW implies IP_HDRINCL: the kernel sends our header as written.
				self._socket = socket.socket(socket.AF_INET, socket.SOCK_RAW, socket.IPPROTO_RAW)
			self._socket.sendto(packet, (destination, 0))

	def close(self) -> None:
		with self._lock:
			if self._socket is not None:
				self._socket.close()
				self._socket = None


def send_resets(resets: list[tuple[str, bytes]], inject: Any) -> int:
	"""Send each RST with inject(destination, packet); return how many were sent."""
	sent = 0
	for destination, packet in resets:
		try:
			inject(destination, packet)
		except OSError:
			continue
		sent += 1
	return sent
