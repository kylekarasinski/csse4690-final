from __future__ import annotations

import random
from collections.abc import Mapping

# Baseline "no effect" settings. The "pass" control command resets to these.
# Units: loss, reorder and corrupt are fractions (0.0-1.0); delay_ms, jitter_ms
# and reorder_timeout_ms are milliseconds; reorder_gap and corrupt_bits are counts;
# bandwidth_kbps is kilobits per second; bandwidth_queue_ms is milliseconds.
# Jitter is an additional non-negative delay in the range [0, jitter_ms],
# as specified by the project plan.
DEFAULTS: dict[str, float] = {
	"loss": 0.0,
	"delay_ms": 0.0,
	"jitter_ms": 0.0,
	# Chance that a packet is held back and released out of order.
	"reorder": 0.0,
	# How many later packets must pass before a held-back packet is released.
	"reorder_gap": 2.0,
	# Safety limit: a held-back packet is released after this long even if
	# not enough later packets arrive (for example, when traffic stops).
	"reorder_timeout_ms": 1000.0,
	# Chance that a packet's payload is corrupted before forwarding.
	# Which kind of corruption (flip, flip-bad, rewrite) is stored in state.py,
	# because it is text rather than a number.
	"corrupt": 0.0,
	# How many payload bits the flip and flip-bad modes change per packet.
	"corrupt_bits": 1.0,
	# Link speed cap in kilobits per second. 0 means no cap.
	"bandwidth_kbps": 0.0,
	# Longest a packet may wait for the capped link; longer waits are dropped,
	# like a router whose queue is full.
	"bandwidth_queue_ms": 1000.0,
}

# Settings that switch an effect on when above zero. Used to label the mode
# (e.g. "loss+reorder"); tuning knobs such as reorder_gap are left out.
EFFECT_KEYS: tuple[str, ...] = ("loss", "delay_ms", "jitter_ms", "reorder", "corrupt", "bandwidth_kbps")

# Settings that are probabilities, so they must stay between 0 and 1.
FRACTION_KEYS: frozenset[str] = frozenset({"loss", "reorder", "corrupt"})

# Settings that must be whole numbers, with their minimum allowed value.
INTEGER_MINIMUMS: dict[str, int] = {"reorder_gap": 1, "corrupt_bits": 1}


def decide(settings: Mapping[str, float]) -> float | None:
	"""Return a delay in seconds, or None when this packet should be dropped."""
	# Loss is checked first: each packet is dropped independently with
	# probability settings["loss"], so a dropped packet is never delayed.
	if random.random() < settings["loss"]:
		return None
	# Jitter adds 0..N milliseconds to the configured base delay.
	delay_ms = settings["delay_ms"] + random.uniform(0, settings["jitter_ms"])
	return delay_ms / 1000


def should_reorder(settings: Mapping[str, float]) -> bool:
	"""Return True when this packet should be held back and released out of order.

	Each packet is chosen independently with probability settings["reorder"].
	Only some packets are held back: if every packet waited for later ones,
	none would ever be released.
	"""
	return random.random() < settings["reorder"]


def should_corrupt(settings: Mapping[str, float]) -> bool:
	"""Return True when this packet's payload should be corrupted.

	Each packet is chosen independently with probability settings["corrupt"].
	"""
	return random.random() < settings["corrupt"]


def link_schedule(now: float, link_free_at: float, size_bytes: int, kbps: float, queue_limit_ms: float) -> tuple[float, float] | None:
	"""Simulate one packet crossing a link capped at kbps.

	The link sends one packet at a time. A packet starts when the link is free
	(or now, if it is already free) and finishes after size * 8 / rate seconds.

	Returns (wait_seconds, new_link_free_at): how long to hold the packet
	before forwarding it, and when the link becomes free again. Returns None
	when the packet would queue longer than queue_limit_ms, meaning it should
	be dropped (the queue is full). All times are in seconds.
	"""
	start = max(now, link_free_at)
	if (start - now) * 1000 > queue_limit_ms:
		return None
	finish = start + size_bytes * 8 / (kbps * 1000)
	return finish - now, finish
