from __future__ import annotations

import math
import threading
import time
from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass

from .corrupt import MODES as CORRUPT_MODES
from .effects import DEFAULTS, EFFECT_KEYS, FRACTION_KEYS, INTEGER_MINIMUMS, decide, link_schedule, should_corrupt, should_reorder

# The only valid counter names.
_COUNTERS = ("seen", "passed", "dropped", "delayed", "reordered", "stalled", "throttled", "corrupted", "reset")
DEFAULT_MAX_HELD_PACKETS = 256


@dataclass
class HeldPacket:
    packet: object
    seen: int
    held_at: float


class RouterState:
    """Thread-safe holder for the live effect settings and packet counters.

    Shared by the NFQUEUE callback, the scheduler thread, and the control
    server's handler threads, so every access goes through one lock.
    """

    def __init__(self, max_held_packets: int = DEFAULT_MAX_HELD_PACKETS) -> None:
        if isinstance(max_held_packets, bool) or not isinstance(max_held_packets, int) or max_held_packets < 1:
            raise ValueError("max_held_packets must be a positive integer")
        self._lock = threading.Lock()
        # Copy so mutating live settings never alters the module-level DEFAULTS.
        self._settings = dict(DEFAULTS)
        self._intercept = False
        self._filter: dict[str, object] = {}
        self._held: dict[int, HeldPacket] = {}
        self._next_packet_id = 1
        self._max_held_packets = max_held_packets
        self._drop_remaining = 0
        self._drop_until = 0.0
        # Corruption kind and rewrite text. The chance itself is the "corrupt"
        # setting; these are kept apart because they are text, not numbers.
        self._corrupt_mode = "flip"
        self._rewrite_old = b""
        self._rewrite_new = b""
        # time.monotonic() value when the current stall ends; 0 means no stall.
        self._stall_until = 0.0
        # time.monotonic() value when the simulated capped link is next free.
        self._link_free_at = 0.0
        # True while a reset is waiting for the next matching TCP segment.
        self._reset_armed = False
        # Counter returns 0 for missing keys, so counters need no initialization.
        self._counts: Counter[str] = Counter()

    def settings(self) -> dict[str, float]:
        """Return a snapshot copy of the current settings."""
        with self._lock:
            # Copy so callers can't mutate shared state or see it change mid-use.
            return dict(self._settings)

    def update_settings(self, updates: Mapping[str, object]) -> dict[str, float]:
        """Validate and apply a partial settings update; return the full new settings.

        All-or-nothing: if any key or value is invalid, ValueError is raised
        and nothing is changed.
        """
        # Reject unknown keys up front so typos don't silently do nothing.
        unknown = set(updates) - set(DEFAULTS)
        if unknown:
            raise ValueError(f"Unknown settings: {', '.join(sorted(unknown))}")

        # Validate everything before taking the lock or touching state.
        validated: dict[str, float] = {}
        for key, raw_value in updates.items():
            # bool is a subclass of int, so float(True) would pass; reject it explicitly.
            if isinstance(raw_value, bool):
                raise ValueError(f"{key} must be a number")
            try:
                value = float(raw_value)
            except (TypeError, ValueError) as exc:
                raise ValueError(f"{key} must be a number") from exc
            # Rejects NaN/inf (which would break random comparisons) and negatives.
            if not math.isfinite(value) or value < 0:
                raise ValueError(f"{key} must be finite and non-negative")
            # Probabilities (loss, reorder) are capped at 1 (100%).
            if key in FRACTION_KEYS and value > 1:
                raise ValueError(f"{key} must be between 0 and 1")
            # Counts (reorder_gap) must be whole numbers with a minimum.
            if key in INTEGER_MINIMUMS and (not value.is_integer() or value < INTEGER_MINIMUMS[key]):
                raise ValueError(f"{key} must be a whole number of at least {INTEGER_MINIMUMS[key]}")
            validated[key] = value

        # Apply the whole batch under one lock so readers never see a half-applied update.
        with self._lock:
            self._settings.update(validated)
            return dict(self._settings)

    def decide(self) -> float | None:
        """Pick a verdict for one packet from a snapshot of the current settings.

        Returns a delay in seconds, or None to drop (see effects.decide).
        """
        # Snapshot first, then decide outside the lock so the RNG work doesn't block other threads.
        return decide(self.settings())

    def should_reorder(self) -> bool:
        """Decide whether one packet is held back for reordering (see effects.should_reorder)."""
        return should_reorder(self.settings())

    def should_corrupt(self) -> bool:
        """Decide whether one packet is corrupted (see effects.should_corrupt)."""
        return should_corrupt(self.settings())

    def bandwidth_wait(self, size_bytes: int) -> float | None:
        """Reserve the capped link for one packet (see effects.link_schedule).

        Returns the seconds to hold the packet (0.0 when there is no cap), or
        None when the link's queue is full and the packet should be dropped.
        """
        settings = self.settings()
        kbps = settings["bandwidth_kbps"]
        if kbps <= 0:
            return 0.0
        # Under the lock, so two packets can never reserve the same link time.
        with self._lock:
            scheduled = link_schedule(time.monotonic(), self._link_free_at, size_bytes, kbps, settings["bandwidth_queue_ms"])
            if scheduled is None:
                return None
            wait, self._link_free_at = scheduled
            return wait

    def set_corruption(self, mode: str, old: bytes = b"", new: bytes = b"") -> None:
        """Choose the corruption mode, plus the text to swap for "rewrite"."""
        if mode not in CORRUPT_MODES:
            raise ValueError(f"corruption mode must be one of: {', '.join(CORRUPT_MODES)}")
        if mode == "rewrite":
            if not old:
                raise ValueError("rewrite needs the text to replace (old)")
            if len(old) != len(new):
                raise ValueError("rewrite text must keep the same length (old and new)")
        with self._lock:
            self._corrupt_mode = mode
            self._rewrite_old = old
            self._rewrite_new = new

    def corruption(self) -> tuple[str, bytes, bytes]:
        """Return (mode, old, new) for the current corruption setup."""
        with self._lock:
            return self._corrupt_mode, self._rewrite_old, self._rewrite_new

    def record(self, counter: str) -> int:
        """Increment a named counter and return its new value (used as the "seen" sequence number)."""
        if counter not in _COUNTERS:
            raise ValueError(f"Unknown counter: {counter}")
        with self._lock:
            self._counts[counter] += 1
            # Returned under the same lock, so concurrent callers get unique values.
            return self._counts[counter]

    def stats(self) -> dict[str, int]:
        """Return a snapshot of all counters, including ones still at zero."""
        with self._lock:
            return {key: self._counts[key] for key in _COUNTERS}

    def mode(self) -> str:
        """Describe active effects as a label, e.g. "loss+delay", or "pass" if none are active."""
        with self._lock:
            if self._intercept:
                return "intercept"
            if self._stall_until > time.monotonic():
                return "stall"
            if self._reset_armed:
                return "reset"
            if self._drop_remaining > 0 or self._drop_until > time.monotonic():
                return "drop"
        settings = self.settings()
        # Any effect above zero is active; strip the unit so keys read "delay", "bandwidth".
        active = [key.removesuffix("_ms").removesuffix("_kbps") for key in EFFECT_KEYS if settings[key] > 0]
        return "+".join(active) if active else "pass"

    def set_intercept(self, enabled: bool) -> None:
        with self._lock:
            self._intercept = enabled

    def intercept_enabled(self) -> bool:
        with self._lock:
            return self._intercept

    def set_filter(self, protocol: str | None = None, port: int | None = None) -> dict[str, object]:
        if protocol is not None and protocol not in {"udp", "tcp"}:
            raise ValueError("protocol must be udp or tcp")
        if port is not None and (isinstance(port, bool) or not isinstance(port, int) or not 1 <= port <= 65535):
            raise ValueError("port must be between 1 and 65535")
        with self._lock:
            self._filter = {key: value for key, value in (("proto", protocol), ("port", port)) if value is not None}
            return dict(self._filter)

    def packet_matches_filter(self, protocol: str | None, source_port: int | None, dest_port: int | None) -> bool:
        with self._lock:
            expected_protocol = self._filter.get("proto")
            expected_port = self._filter.get("port")
        if expected_protocol is not None and protocol != expected_protocol:
            return False
        if expected_port is not None and expected_port not in (source_port, dest_port):
            return False
        return True

    def filter_settings(self) -> dict[str, object]:
        with self._lock:
            return dict(self._filter)

    def set_drop(self, count: int | None = None, seconds: float | None = None) -> None:
        if (count is None) == (seconds is None):
            raise ValueError("specify either a packet count or a duration")
        if count is not None and (isinstance(count, bool) or not isinstance(count, int) or count < 1):
            raise ValueError("drop count must be a positive integer")
        if seconds is not None and (isinstance(seconds, bool) or not isinstance(seconds, (int, float)) or not math.isfinite(seconds) or seconds <= 0):
            raise ValueError("drop duration must be finite and positive")
        with self._lock:
            self._drop_remaining = count or 0
            self._drop_until = time.monotonic() + seconds if seconds is not None else 0.0

    def start_stall(self, seconds: float) -> float:
        """Hold every matching packet for the next `seconds`; return when the stall ends (monotonic)."""
        if isinstance(seconds, bool) or not isinstance(seconds, (int, float)) or not math.isfinite(seconds) or seconds <= 0:
            raise ValueError("stall duration must be finite and positive")
        with self._lock:
            self._stall_until = time.monotonic() + seconds
            return self._stall_until

    def stall_deadline(self) -> float | None:
        """Return when the current stall ends (monotonic), or None when no stall is active."""
        with self._lock:
            if self._stall_until > time.monotonic():
                return self._stall_until
            return None

    def stall_remaining(self) -> float:
        """Seconds left in the current stall (0.0 when none), for the dashboard."""
        with self._lock:
            return max(0.0, self._stall_until - time.monotonic())

    def arm_reset(self) -> None:
        """Arm a one-shot reset: the next matching TCP segment triggers it."""
        with self._lock:
            self._reset_armed = True

    def consume_reset(self) -> bool:
        """Return True once if a reset is armed, disarming it. False otherwise."""
        with self._lock:
            if self._reset_armed:
                self._reset_armed = False
                return True
            return False

    def reset_armed(self) -> bool:
        """Whether a reset is currently armed (read-only, for the dashboard)."""
        with self._lock:
            return self._reset_armed

    def clear_reset(self) -> None:
        """Disarm a pending reset (used by pass and quit)."""
        with self._lock:
            self._reset_armed = False

    def held_count(self) -> int:
        """How many packets the intercept table currently holds (for the dashboard)."""
        with self._lock:
            return len(self._held)

    def clear_stall(self) -> None:
        """End any stall early. Packets already held are released by the caller."""
        with self._lock:
            self._stall_until = 0.0

    def clear_drop(self) -> None:
        with self._lock:
            self._drop_remaining = 0
            self._drop_until = 0.0

    def consume_drop(self) -> bool:
        with self._lock:
            if self._drop_remaining > 0:
                self._drop_remaining -= 1
                return True
            if self._drop_until > 0 and time.monotonic() < self._drop_until:
                return True
            self._drop_until = 0.0
            return False

    def hold(self, packet: object, seen: int) -> int | None:
        with self._lock:
            if len(self._held) >= self._max_held_packets:
                return None
            packet.retain()
            packet_id = self._next_packet_id
            self._next_packet_id += 1
            self._held[packet_id] = HeldPacket(packet, seen, time.monotonic())
            return packet_id

    def held_packets(self) -> list[tuple[int, HeldPacket]]:
        with self._lock:
            return list(self._held.items())

    def held_packet(self, packet_id: int) -> HeldPacket:
        with self._lock:
            try:
                return self._held[packet_id]
            except KeyError as exc:
                raise ValueError(f"unknown held packet id: {packet_id}") from exc

    def take_held(self, packet_id: int) -> HeldPacket:
        with self._lock:
            try:
                return self._held.pop(packet_id)
            except KeyError as exc:
                raise ValueError(f"unknown held packet id: {packet_id}") from exc

    def take_all_held(self) -> list[tuple[int, HeldPacket]]:
        with self._lock:
            packets = list(self._held.items())
            self._held.clear()
            return packets