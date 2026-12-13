"""Shared message format for the chaos router test apps.

Data message (UDP: one per datagram, TCP: one per line):
    {"run": "<id>", "proto": "udp"|"tcp", "seq": 17, "sent_at": 1765480000.123,
     "body": "<text>", "hash": "<sha256 hex>"}

The hash covers every field except "hash" itself (canonical JSON), so an edit to
seq, sent_at or body is detected, not only an edit to the body.

Report (server -> client, management network, one JSON object per line):
    {"type": "report", "verdict": "GOOD"|"BAD", "run": ..., "proto": ..., "seq": 17, "reason": ...}
    {"type": "summary", ...}   (reply to a {"cmd": "summary"} request)
"""
from __future__ import annotations

import hashlib
import json
import re
import time
from typing import Any

DATA_UDP_PORT = 5000
DATA_TCP_PORT = 5001
REPORT_PORT = 5002

_SEQ_RE = re.compile(rb'"seq"\s*:\s*(\d+)')


def digest(fields: dict[str, Any]) -> str:
    canonical = json.dumps({k: v for k, v in fields.items() if k != "hash"}, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode()).hexdigest()


def make_message(run: str, proto: str, seq: int, body: str) -> dict[str, Any]:
    msg = {"run": run, "proto": proto, "seq": seq, "sent_at": time.time(), "body": body}
    msg["hash"] = digest(msg)
    return msg


def encode(msg: dict[str, Any]) -> bytes:
    return json.dumps(msg, separators=(",", ":")).encode()


def check(raw: bytes) -> tuple[dict[str, Any] | None, str | None]:
    """Return (message, reason). reason is None when the message is intact."""
    try:
        msg = json.loads(raw)
        if not isinstance(msg, dict):
            raise ValueError("not an object")
    except (ValueError, UnicodeDecodeError):
        return None, "unparseable"
    if msg.get("hash") != digest(msg):
        return msg, "hash mismatch"
    return msg, None


def guess_seq(raw: bytes) -> int | None:
    """Best-effort seq from a damaged message, so a BAD report can still name it."""
    match = _SEQ_RE.search(raw)
    return int(match.group(1)) if match else None


def seqs_in(raw: bytes) -> list[int]:
    """Every seq found in a payload (a TCP segment can carry several lines)."""
    return [int(m) for m in _SEQ_RE.findall(raw)]