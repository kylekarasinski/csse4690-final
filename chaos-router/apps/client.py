#!/usr/bin/env python3
"""Test client (vm1). Sends numbered, timestamped, hashed messages to vm2 and
prints vm2's GOOD / BAD report for each one, or NO REPORT after a timeout.

    python apps/client.py --proto udp --server 10.0.2.2 --report-server 10.0.9.3 \
        --count 200 --rate 20 --label loss=10 --log logs/client.jsonl

Data goes to --server (through the router). Reports come from --report-server
(vm2's management address, never through the router). Without a management
network, point --report-server at vm2's data address and keep the report port
out of the NFQUEUE rule.
"""
from __future__ import annotations

import argparse
import json
import socket
import threading
import time
import uuid
from pathlib import Path
from typing import Any

try:  # imported as apps.client / apps.server
    from . import msg as m
except ImportError:  # run as a script: python apps/client.py
    import msg as m


class Client:
    def __init__(self, a: argparse.Namespace) -> None:
        self.a = a
        self.run = f"{a.proto}-{time.strftime('%H%M%S')}-{uuid.uuid4().hex[:4]}"
        self.lock = threading.Lock()
        self.log_path = Path(a.log) if a.log else None
        if self.log_path:
            self.log_path.parent.mkdir(parents=True, exist_ok=True)
        self.pending: dict[int, float] = {}   # seq -> report deadline
        self.verdicts: dict[int, str] = {}    # seq -> first verdict (GOOD/BAD/NO REPORT)
        self.summary: dict[str, Any] | None = None
        self.summary_ready = threading.Event()

    def log(self, record: dict[str, Any]) -> None:
        record = {"run": self.run, "proto": self.a.proto, "label": self.a.label, **record}
        cc = getattr(self.a, "cc", None)
        if cc:
            record["cc"] = cc
        if self.log_path:
            with self.lock, self.log_path.open("a", encoding="utf-8") as f:
                f.write(json.dumps(record, sort_keys=True) + "\n")

    def say(self, text: str) -> None:
        if not self.a.quiet:
            print(text, flush=True)

    # ---- reports from vm2 ----
    def read_reports(self, sock: socket.socket) -> None:
        try:
            for line in sock.makefile("rb"):
                try:
                    rep = json.loads(line)
                except ValueError:
                    continue
                if rep.get("type") == "summary" and rep.get("run") == self.run:
                    self.summary = rep
                    self.summary_ready.set()
                elif rep.get("type") == "report" and self.owns(rep):
                    self.on_report(rep)
        except OSError:
            pass

    def owns(self, rep: dict[str, Any]) -> bool:
        """True if a report is about this client's messages.

        The server sends every report to every report connection. A damaged
        message can lose its run id, so a report with no run is still taken,
        but only if it arrived on this client's protocol (the server sets proto
        from the socket it read, not from the damaged message). Without that
        check, a UDP and a TCP client running at once both claim it.
        """
        if rep.get("run") == self.run:
            return True
        return rep.get("run") is None and rep.get("proto") == self.a.proto

    def on_report(self, rep: dict[str, Any]) -> None:
        seq, verdict, now = rep.get("seq"), rep.get("verdict"), time.time()
        with self.lock:
            late = seq not in self.pending and self.verdicts.get(seq) == "NO REPORT"
            first = seq in self.pending
            self.pending.pop(seq, None)
            if first:
                self.verdicts[seq] = verdict
        kind = "late_report" if late else ("report" if first else "extra_report")
        self.log({"event": kind, "seq": seq, "verdict": verdict, "reason": rep.get("reason"), "at": now})
        reason = f" ({rep['reason']})" if rep.get("reason") else ""
        self.say(f"{verdict} seq={seq}{reason}" + (" [late]" if late else "") + (" [duplicate]" if kind == "extra_report" else ""))

    def expire(self) -> None:
        now = time.time()
        with self.lock:
            expired = sorted(s for s, deadline in self.pending.items() if deadline <= now)
            for s in expired:
                del self.pending[s]
                self.verdicts[s] = "NO REPORT"
        for s in expired:
            self.log({"event": "no_report", "seq": s, "at": now})
            self.say(f"NO REPORT seq={s}")

    # ---- sending ----
    def run_test(self) -> int:
        a = self.a
        report = socket.create_connection((a.report_server, a.report_port), timeout=5)
        report.settimeout(None)
        threading.Thread(target=self.read_reports, args=(report,), daemon=True).start()
        # Round-trip once so the server has registered this report connection
        # before any data is sent; otherwise early reports go to nobody.
        report.sendall((json.dumps({"cmd": "summary", "run": self.run, "proto": a.proto, "sent": 0}) + "\n").encode())
        self.summary_ready.wait(5)
        self.summary_ready.clear()
        self.summary = None

        cc = getattr(a, "cc", None)  # optional: tests and older callers may not set it
        if a.proto == "tcp":
            data = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            if cc:
                # Linux only. Set before connect() so the whole connection uses it.
                try:
                    data.setsockopt(socket.IPPROTO_TCP, socket.TCP_CONGESTION, cc.encode())
                except (AttributeError, OSError) as exc:
                    raise SystemExit(f"cannot use congestion control {cc!r}: {exc}. "
                                     "Check: sysctl net.ipv4.tcp_available_congestion_control "
                                     "(for bbr: sudo modprobe tcp_bbr)")
            data.settimeout(5)
            data.connect((a.server, a.tcp_port))
            in_use = data.getsockopt(socket.IPPROTO_TCP, socket.TCP_CONGESTION, 16).split(b"\0")[0].decode() \
                if hasattr(socket, "TCP_CONGESTION") else None
            data.settimeout(None)
            # One message per segment where possible, so router log lines map to seqs.
            data.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            send = lambda payload: data.sendall(payload + b"\n")
        else:
            data = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            send = lambda payload: data.sendto(payload, (a.server, a.udp_port))

        self.say(f"run {self.run}: {a.count} {a.proto.upper()} messages to {a.server} at {a.rate}/s")
        self.log({"event": "start", "at": time.time(), "count": a.count, "rate": a.rate, "server": a.server,
                  "body_size": getattr(a, "body_size", None), "cc_in_use": in_use if a.proto == "tcp" else None})
        body_pad = "x" * max(0, a.body_size)
        interval = 1 / a.rate if a.rate > 0 else 0.0  # --rate 0: send as fast as the socket allows
        next_send = time.monotonic()
        sent = 0  # messages actually sent: fewer than --count if the connection is reset
        try:
            for seq in range(a.count):
                msg = m.make_message(self.run, a.proto, seq, f"msg {seq} {body_pad}")
                with self.lock:
                    self.pending[seq] = msg["sent_at"] + a.timeout
                payload = m.encode(msg)
                send(payload)
                sent = seq + 1
                self.log({"event": "sent", "seq": seq, "sent_at": msg["sent_at"], "hash": msg["hash"], "bytes": len(payload)})
                self.expire()
                if interval:
                    next_send += interval
                    time.sleep(max(0.0, next_send - time.monotonic()))
        except OSError as exc:  # TCP reset or unreachable
            self.say(f"data connection error: {exc}")
            self.log({"event": "send_error", "error": str(exc), "at": time.time()})

        # Wait for the last reports or their timeouts.
        while True:
            self.expire()
            with self.lock:
                if not self.pending:
                    break
            time.sleep(0.05)
        if a.proto == "tcp":
            data.close()

        report.sendall((json.dumps({"cmd": "summary", "run": self.run, "proto": a.proto, "sent": sent}) + "\n").encode())
        self.summary_ready.wait(5)
        report.close()

        counts = {v: list(self.verdicts.values()).count(v) for v in ("GOOD", "BAD", "NO REPORT")}
        self.log({"event": "end", "at": time.time(), **counts, "server_summary": self.summary})
        print(json.dumps({"run": self.run, "label": a.label, "client": counts, "server": self.summary}, indent=2), flush=True)
        return 0


def main() -> int:
    p = argparse.ArgumentParser(description="Chaos router test client (vm1)")
    p.add_argument("--proto", choices=("udp", "tcp"), default="udp")
    p.add_argument("--server", default="10.0.2.2", help="vm2 data address (through the router)")
    p.add_argument("--udp-port", type=int, default=m.DATA_UDP_PORT)
    p.add_argument("--tcp-port", type=int, default=m.DATA_TCP_PORT)
    p.add_argument("--report-server", default=None, help="vm2 management address (default: --server)")
    p.add_argument("--report-port", type=int, default=m.REPORT_PORT)
    p.add_argument("--count", type=int, default=100)
    p.add_argument("--rate", type=float, default=20, help="messages per second (0 = as fast as possible, for bulk tests)")
    p.add_argument("--cc", default=None, help="TCP congestion control, e.g. cubic, reno, bbr (Linux only)")
    p.add_argument("--timeout", type=float, default=3.0, help="seconds before NO REPORT")
    p.add_argument("--body-size", type=int, default=32, help="padding bytes per message")
    p.add_argument("--label", default="baseline", help="experiment label, e.g. loss=10")
    p.add_argument("--log", default="logs/client.jsonl")
    p.add_argument("--quiet", action="store_true", help="only print the final summary")
    a = p.parse_args()
    a.report_server = a.report_server or a.server
    return Client(a).run_test()


if __name__ == "__main__":
    raise SystemExit(main())
