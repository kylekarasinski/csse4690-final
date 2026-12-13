from __future__ import annotations

import threading
import time
from dataclasses import dataclass
from typing import Any

from .log import RouterLog
from .state import RouterState


@dataclass
class ReorderedPacket:
	"""A packet held back so that later packets overtake it."""

	packet: Any
	seen: int
	held_at: float
	# Later packets that still have to pass before this one is released.
	remaining: int
	# time.monotonic() value after which it is released regardless of traffic.
	deadline: float


class ReorderBuffer:
	"""Thread-safe store of held-back packets.

	It only tracks packets and reports which are due. The caller gives the
	verdicts (see release()), so this class never touches the network itself.
	"""

	def __init__(self, max_packets: int = 256) -> None:
		self._lock = threading.Lock()
		self._packets: list[ReorderedPacket] = []
		self._max_packets = max_packets

	def hold(self, packet: Any, seen: int, gap: int, timeout_seconds: float) -> bool:
		"""Hold a packet back. Returns False when the buffer is full (the caller passes it on)."""
		now = time.monotonic()
		with self._lock:
			if len(self._packets) >= self._max_packets:
				return False
			# Keep the packet valid after the NFQUEUE callback returns.
			packet.retain()
			self._packets.append(ReorderedPacket(packet, seen, now, gap, now + timeout_seconds))
			return True

	def packet_passed(self) -> list[ReorderedPacket]:
		"""Count one later packet past every held packet; return those now due, oldest first."""
		with self._lock:
			for entry in self._packets:
				entry.remaining -= 1
			return self._take(lambda entry: entry.remaining <= 0)

	def expired(self) -> list[ReorderedPacket]:
		"""Return held packets whose timeout has passed, oldest first."""
		now = time.monotonic()
		with self._lock:
			return self._take(lambda entry: entry.deadline <= now)

	def take_all(self) -> list[ReorderedPacket]:
		"""Return every held packet, oldest first (used by pass, quit and shutdown)."""
		with self._lock:
			return self._take(lambda _entry: True)

	def __len__(self) -> int:
		with self._lock:
			return len(self._packets)

	def _take(self, is_due) -> list[ReorderedPacket]:
		# Caller holds the lock. List order is arrival order, so due packets
		# keep their original order relative to each other.
		due = [entry for entry in self._packets if is_due(entry)]
		self._packets = [entry for entry in self._packets if not is_due(entry)]
		return due


def release(entries: list[ReorderedPacket], state: RouterState, router_log: RouterLog) -> int:
	"""Accept held-back packets and log each one. Returns how many were released.

	The release is logged as "passed" with delay_ms set to the time held, the
	same way the delay scheduler logs releases, so analysis/compare.py counts
	only the "reordered" arrival line and not a duplicate.
	"""
	now = time.monotonic()
	for entry in entries:
		router_log.write(entry.packet, "passed", (now - entry.held_at) * 1000, entry.seen)
		entry.packet.accept()
		state.record("passed")
	return len(entries)
