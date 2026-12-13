from __future__ import annotations

import random
from typing import Any

from .packet import replace_payload_same_length, transport_payload

# The supported corruption modes.
#   flip      flip random payload bits, recompute the checksum: the receiver's
#             OS accepts the packet and the app gets wrong data
#   flip-bad  flip random payload bits, leave the checksum invalid: the
#             receiver's OS discards the packet (TCP then retransmits)
#   rewrite   replace every occurrence of one byte string with another of the
#             same length, recompute the checksum
MODES: tuple[str, ...] = ("flip", "flip-bad", "rewrite")

# Which checksum behaviour each mode uses (see packet.py: "fix" or "break").
CHECKSUM_FOR_MODE: dict[str, str] = {"flip": "fix", "flip-bad": "break", "rewrite": "fix"}


def flip_bits(payload: bytes, count: int, rng: random.Random | Any = random) -> bytes:
	"""Return a copy of payload with count distinct, randomly chosen bits flipped.

	If the payload has fewer bits than count, every bit is flipped.
	"""
	data = bytearray(payload)
	total_bits = len(data) * 8
	for bit in rng.sample(range(total_bits), min(count, total_bits)):
		# bit // 8 picks the byte; 1 << (bit % 8) picks the bit inside it.
		data[bit // 8] ^= 1 << (bit % 8)
	return bytes(data)


def rewrite_bytes(payload: bytes, old: bytes, new: bytes) -> bytes:
	"""Replace every occurrence of old with new. They must be the same length."""
	if len(old) != len(new):
		raise ValueError("rewrite text must keep the same length")
	return payload.replace(old, new)


def plan_corruption(packet: Any, mode: str, bits: int, old: bytes = b"", new: bytes = b"") -> bytes | None:
	"""Work out the corrupted payload without changing the packet.

	Returns None when there is nothing to corrupt: a packet with no UDP/TCP
	payload (e.g. a TCP ACK or SYN), or a rewrite whose text is not present.
	Planning first lets the router log the packet while its message sequence
	numbers are still readable, and only then change it (see apply_corruption).
	"""
	payload = transport_payload(packet)
	if not payload:
		return None
	if mode == "rewrite":
		if not old or old not in payload:
			return None
		return rewrite_bytes(payload, old, new)
	return flip_bits(payload, bits)


def apply_corruption(packet: Any, mode: str, corrupted_payload: bytes) -> None:
	"""Write a payload from plan_corruption into the packet with the mode's checksum behaviour."""
	replace_payload_same_length(packet, corrupted_payload, CHECKSUM_FOR_MODE[mode])
