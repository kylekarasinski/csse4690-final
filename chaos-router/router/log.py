from __future__ import annotations

import json
import re
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


_SEQ_RE = re.compile(rb'"seq"\s*:\s*(\d+)')
_RUN_RE = re.compile(rb'"run"\s*:\s*"([^"]{1,64})"')


def packet_fields(packet: Any) -> dict[str, Any]:
    """Protocol, ports and the test apps' run/seq values for one IPv4 packet.

    Lets analysis/compare.py join the router log with the client and server logs.
    A TCP segment can carry several messages, so "seqs" is a list. Never raises:
    a packet that can't be parsed simply gets no extra fields.
    """
    try:
        raw = packet.get_payload() if hasattr(packet, "get_payload") else bytes(packet)
        if len(raw) < 20 or raw[0] >> 4 != 4:
            return {}
        ihl = (raw[0] & 0x0F) * 4
        proto = raw[9]
        if proto == 17:
            name, data_at = "udp", ihl + 8
        elif proto == 6:
            name, data_at = "tcp", ihl + (raw[ihl + 12] >> 4) * 4
        else:
            return {"proto": proto}
        fields: dict[str, Any] = {
            "proto": name,
            "sport": int.from_bytes(raw[ihl:ihl + 2], "big"),
            "dport": int.from_bytes(raw[ihl + 2:ihl + 4], "big"),
        }
        if name == "tcp":
            fields["tcp_seq"] = int.from_bytes(raw[ihl + 4:ihl + 8], "big")
            flags = raw[ihl + 13]
            fields["flags"] = "".join(c for bit, c in ((1, "F"), (2, "S"), (4, "R"), (8, "P"), (16, "A")) if flags & bit)
        payload = raw[data_at:]
        fields["payload_len"] = len(payload)
        seqs = [int(s) for s in _SEQ_RE.findall(payload)]
        if seqs:
            fields["seqs"] = seqs
        run = _RUN_RE.search(payload)
        if run:
            fields["run"] = run.group(1).decode("ascii", "replace")
        return fields
    except Exception:
        return {}


class RouterLog:
    """Appends one JSON object per line (JSONL) describing each packet verdict.

    Logging is disabled (every write is a no-op) when constructed with no path.
    """

    def __init__(self, path: str | None) -> None:
        self.path = Path(path) if path else None
        # Serializes writes: packets are logged from both the NFQUEUE callback
        # (main thread) and the scheduler thread, so lines must not interleave.
        self._lock = threading.Lock()
        if self.path:
            # Create the log's parent directory up front rather than on first write.
            self.path.parent.mkdir(parents=True, exist_ok=True)

    def write(self, packet: Any, action: str, delay_ms: float | None = None, seen: int | None = None, extra: dict[str, Any] | None = None) -> None:
        """Log one packet event.

        action is the verdict ("passed", "dropped", "delayed"); delay_ms and
        seen are included only when provided. extra adds further fields, such
        as {"corrupt": "flip"} for a packet the router is about to corrupt.
        """
        # Logging disabled: skip all the work below.
        if self.path is None:
            return

        # NetfilterQueue packets expose get_payload_len(); other packet types
        # (e.g. test doubles) fall back to measuring their raw bytes.
        if hasattr(packet, "get_payload_len"):
            length = packet.get_payload_len()
        else:
            length = len(bytes(packet))

        # UTC ISO-8601 timestamp so logs are unambiguous across timezones.
        record: dict[str, Any] = {"time": datetime.now(timezone.utc).isoformat(), "action": action, "length": length}
        # Optional fields: only present when the packet/caller supplies them.
        if hasattr(packet, "hw_protocol"):
            record["hw_protocol"] = packet.hw_protocol
        record.update(packet_fields(packet))
        if delay_ms is not None:
            record["delay_ms"] = round(delay_ms, 3)
        if seen is not None:
            record["seen"] = seen
        if extra:
            record.update(extra)

        with self._lock:
            # Reopened in append mode on every call: slower than keeping a handle
            # open, but needs no close()/flush handling and survives log rotation.
            with self.path.open("a", encoding="utf-8") as log_file:
                # sort_keys gives a stable field order, which keeps lines diff/grep-friendly.
                log_file.write(json.dumps(record, sort_keys=True) + "\n")