#!/usr/bin/env python3
"""Test server (vm2). Receives UDP and TCP data, checks each message, reports to the client.

Data arrives on the chaos-controlled path. Reports go out on the report port, which
should be bound to the management address so the router never touches them.

    python apps/server.py --log logs/server.jsonl --report-host 10.0.9.3

Each data message gets a report pushed to every connected report client:
    {"type":"report","verdict":"GOOD","seq":17,...}  or  "BAD" with a reason.
A report client can send {"cmd":"summary","run":"<id>","proto":"udp","sent":N}
and gets back the end-of-run summary (missing, out-of-order, jitter).
"""
from __future__ import annotations

import argparse
import json
import socket
import sys
import threading
import time
from collections import defaultdict
from pathlib import Path
from typing import Any

try:  # imported as apps.client / apps.server
    from . import msg as m
except ImportError:  # run as a script: python apps/client.py
    import msg as m


class Server:
    def __init__(self, log_path: str | None) -> None:
        self.lock = threading.Lock()
        self.log_path = Path(log_path) if log_path else None
        if self.log_path:
            self.log_path.parent.mkdir(parents=True, exist_ok=True)
        # (run, proto) -> list of (seq, sent_at, recv_at) for intact messages, arrival order
        self.arrivals: dict[tuple[str, str], list[tuple[int, float, float]]] = defaultdict(list)
        self.bad: dict[tuple[str, str], int] = defaultdict(int)
        self.report_conns: list[socket.socket] = []

    # ---- logging and reporting ----
    def log(self, record: dict[str, Any]) -> None:
        line = json.dumps(record, sort_keys=True)
        if record.get("event") == "recv":
            reason = f" ({record['reason']})" if record.get("reason") else ""
            text = f"{record['verdict']} {record['proto']} seq={record['seq']}{reason}"
        else:
            text = line
        # One write per line: the UDP and TCP threads print at the same time, and
        # print() writes the text and the newline separately, so lines could merge.
        sys.stdout.write(text + "\n")
        sys.stdout.flush()
        if self.log_path:
            with self.lock, self.log_path.open("a", encoding="utf-8") as f:
                f.write(line + "\n")

    def push_report(self, report: dict[str, Any]) -> None:
        data = (json.dumps(report) + "\n").encode()
        with self.lock:
            conns = list(self.report_conns)
        for conn in conns:
            try:
                conn.sendall(data)
            except OSError:
                with self.lock:
                    if conn in self.report_conns:
                        self.report_conns.remove(conn)

    def handle_message(self, raw: bytes, proto: str, peer: Any) -> None:
        recv_at = time.time()
        msg, reason = m.check(raw)
        seq = msg.get("seq") if isinstance(msg, dict) and isinstance(msg.get("seq"), int) else m.guess_seq(raw)
        run = msg.get("run") if isinstance(msg, dict) else None
        verdict = "GOOD" if reason is None else "BAD"
        record = {
            "event": "recv", "proto": proto, "run": run, "seq": seq, "recv_at": recv_at,
            "sent_at": msg.get("sent_at") if isinstance(msg, dict) else None,
            "parsed": msg is not None, "hash_ok": reason is None, "verdict": verdict,
            "reason": reason, "length": len(raw), "peer": str(peer),
        }
        if reason is not None:
            record["raw"] = raw[:200].decode("utf-8", "replace")
        self.log(record)
        if run is not None:
            with self.lock:
                if reason is None and isinstance(msg.get("sent_at"), (int, float)):
                    self.arrivals[(run, proto)].append((seq, msg["sent_at"], recv_at))
                elif reason is not None:
                    self.bad[(run, proto)] += 1
        self.push_report({"type": "report", "verdict": verdict, "run": run, "proto": proto, "seq": seq, "reason": reason})

    # ---- data paths ----
    def udp_loop(self, host: str, port: int) -> None:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind((host, port))
        while True:
            raw, peer = sock.recvfrom(65535)
            self.handle_message(raw, "udp", peer)

    def tcp_loop(self, host: str, port: int) -> None:
        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        srv.bind((host, port))
        srv.listen()
        while True:
            conn, peer = srv.accept()
            threading.Thread(target=self.tcp_conn, args=(conn, peer), daemon=True).start()

    def tcp_conn(self, conn: socket.socket, peer: Any) -> None:
        self.log({"event": "tcp_open", "peer": str(peer), "at": time.time()})
        with conn, conn.makefile("rb") as stream:
            try:
                for line in stream:
                    line = line.rstrip(b"\r\n")
                    if line:
                        self.handle_message(line, "tcp", peer)
                end = "tcp_close"
            except OSError as exc:  # e.g. connection reset by the router's reset effect
                end = f"tcp_error: {exc}"
        self.log({"event": end, "peer": str(peer), "at": time.time()})

    # ---- report channel ----
    def report_loop(self, host: str, port: int) -> None:
        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        srv.bind((host, port))
        srv.listen()
        while True:
            conn, _ = srv.accept()
            conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            with self.lock:
                self.report_conns.append(conn)
            threading.Thread(target=self.report_conn, args=(conn,), daemon=True).start()

    def report_conn(self, conn: socket.socket) -> None:
        try:
            for line in conn.makefile("rb"):
                try:
                    req = json.loads(line)
                except ValueError:
                    continue
                if req.get("cmd") == "summary":
                    summary = self.summary(str(req.get("run")), str(req.get("proto")), int(req.get("sent", 0)))
                    self.log({"event": "summary", **summary})
                    conn.sendall((json.dumps(summary) + "\n").encode())
        except OSError:
            pass
        finally:
            with self.lock:
                if conn in self.report_conns:
                    self.report_conns.remove(conn)
            conn.close()

    def summary(self, run: str, proto: str, sent: int) -> dict[str, Any]:
        with self.lock:
            got = list(self.arrivals.get((run, proto), []))
            bad = self.bad.get((run, proto), 0)
        seqs = [s for s, _, _ in got]
        unique = set(seqs)
        missing = sorted(set(range(sent)) - unique)
        out_of_order, highest = 0, -1
        for s in seqs:
            if s < highest:
                out_of_order += 1
            highest = max(highest, s)
        delays = [(r - s) * 1000 for _, s, r in got]
        ipdv = [abs(delays[i] - delays[i - 1]) for i in range(1, len(delays))]
        return {
            "type": "summary", "run": run, "proto": proto, "sent": sent,
            "received_good": len(unique), "received_bad": bad, "duplicates": len(seqs) - len(unique),
            "missing": len(missing), "missing_seqs": missing[:50],
            "loss_pct": round(100 * len(missing) / sent, 2) if sent else 0.0,
            "out_of_order": out_of_order,
            "avg_delay_ms": round(sum(delays) / len(delays), 3) if delays else None,
            "jitter_ms": round(sum(ipdv) / len(ipdv), 3) if ipdv else None,
        }


def main() -> None:
    p = argparse.ArgumentParser(description="Chaos router test server (vm2)")
    p.add_argument("--host", default="0.0.0.0", help="data address (chaos path)")
    p.add_argument("--udp-port", type=int, default=m.DATA_UDP_PORT)
    p.add_argument("--tcp-port", type=int, default=m.DATA_TCP_PORT)
    p.add_argument("--report-host", default="0.0.0.0", help="management address for reports")
    p.add_argument("--report-port", type=int, default=m.REPORT_PORT)
    p.add_argument("--log", default="logs/server.jsonl")
    a = p.parse_args()

    server = Server(a.log)
    for target, args in ((server.udp_loop, (a.host, a.udp_port)), (server.tcp_loop, (a.host, a.tcp_port)), (server.report_loop, (a.report_host, a.report_port))):
        threading.Thread(target=target, args=args, daemon=True).start()
    print(f"server: udp {a.host}:{a.udp_port}  tcp {a.host}:{a.tcp_port}  reports {a.report_host}:{a.report_port}", flush=True)
    try:
        while True:
            time.sleep(3600)
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
