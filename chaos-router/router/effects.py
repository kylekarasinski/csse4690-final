from __future__ import annotations

import random
from collections.abc import Mapping

# Baseline "no effect" settings: no loss, no delay, no jitter.
# The "pass" control command resets to these. Units: loss is a fraction
# (0.0-1.0), delay_ms and jitter_ms are milliseconds. Jitter is an additional
# non-negative delay in the range [0, jitter_ms], as specified by the project plan.
DEFAULTS: dict[str, float] = {"loss": 0.0, "delay_ms": 0.0, "jitter_ms": 0.0}


def decide(settings: Mapping[str, float]) -> float | None:
	"""Return a delay in seconds, or None when this packet should be dropped."""
	# Loss is checked first: each packet is dropped independently with
	# probability settings["loss"], so a dropped packet is never delayed.
	if random.random() < settings["loss"]:
		return None
	# Jitter adds 0..N milliseconds to the configured base delay.
	delay_ms = settings["delay_ms"] + random.uniform(0, settings["jitter_ms"])
	return delay_ms / 1000