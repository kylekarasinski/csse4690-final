#!/usr/bin/env python3
"""Point-and-click control panel for the Chaos Router, in a web browser.

    python gui/gui_server.py --router 10.0.9.1 --logs logs/        # then open http://127.0.0.1:8080
    sudo ./scripts/live_demo.sh --gui                                # starts all of it on one machine

The page needs no installs and no internet. Every button sends the same command
a person would type in control/control_cli.py, through the same parser, so the
GUI and the CLI can never disagree about what a command means. Statistics come
from the vm1 client and vm2 server logs in --logs, like the CLI's `results`.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import threading
import time
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Deque, Dict, List, Optional, Tuple

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "control"))
import control_cli as cli  # noqa: E402

RECENT = 60  # messages shown as coloured dots per stream


class Stream:
	"""Running totals for one protocol, across every connection (client run) it had.

	When the TCP connection is cut, live_demo.sh starts a new client run; its
	messages add to the same totals, so the panel carries on counting.
	"""

	def __init__(self, run: str, proto: str) -> None:
		self.run, self.proto = run, proto
		self.sent = 0
		self.cuts = 0
		self.verdicts: Dict[Tuple[str, int], str] = {}
		self.recent: Deque[Tuple[int, str]] = deque(maxlen=RECENT)
		self.error: Optional[str] = None
		self.delay_sum = self.delay_n = 0.0
		self.jitter_sum = self.jitter_n = 0.0
		self.last_delay: Optional[float] = None
		self.last_delay_ms: Optional[float] = None

	def verdict(self, run: str, seq: int, verdict: str) -> None:
		if (run, seq) in self.verdicts:
			return  # the first verdict stands, as the client counts it
		self.verdicts[(run, seq)] = verdict
		self.recent.append((seq, verdict))

	def arrived(self, delay_ms: float) -> None:
		self.delay_sum += delay_ms
		self.delay_n += 1
		if self.last_delay is not None:
			self.jitter_sum += abs(delay_ms - self.last_delay)
			self.jitter_n += 1
		self.last_delay = self.last_delay_ms = delay_ms

	def summary(self) -> Dict[str, Any]:
		v = list(self.verdicts.values())
		decided = len(v)
		return {
			"run": self.run, "proto": self.proto, "sent": self.sent,
			"good": v.count("GOOD"), "bad": v.count("BAD"), "lost": v.count("NO REPORT"),
			"waiting": max(0, self.sent - decided),
			"lost_pct": round(100.0 * v.count("NO REPORT") / decided, 1) if decided else 0.0,
			"delay_ms": round(self.delay_sum / self.delay_n, 1) if self.delay_n else None,
			"last_delay_ms": round(self.last_delay_ms, 1) if self.last_delay_ms is not None else None,
			"jitter_ms": round(self.jitter_sum / self.jitter_n, 1) if self.jitter_n else None,
			"recent": [verdict for _, verdict in self.recent],
			"error": self.error,
			"cuts": self.cuts,
		}


class LogWatcher:
	"""Reads only the new part of client.jsonl and server.jsonl on each call."""

	def __init__(self, log_dir: Optional[str]) -> None:
		self.log_dir = log_dir
		self.offsets: Dict[str, int] = {}
		self.streams: Dict[str, Stream] = {}  # by protocol
		self.run_proto: Dict[str, str] = {}
		self.lock = threading.Lock()

	def _new_lines(self, name: str) -> List[Dict[str, Any]]:
		if not self.log_dir:
			return []
		path = os.path.join(self.log_dir, name)
		try:
			size = os.path.getsize(path)
		except OSError:
			return []
		start = self.offsets.get(name, 0)
		if size < start:  # file was replaced: start again
			start = 0
			self.streams.clear()
			self.run_proto.clear()
		with open(path, "rb") as f:
			f.seek(start)
			data = f.read(size - start)
		end = data.rfind(b"\n") + 1  # leave a half-written last line for next time
		self.offsets[name] = start + end
		rows = []
		for line in data[:end].splitlines():
			try:
				rows.append(json.loads(line))
			except ValueError:
				continue
		return rows

	def update(self) -> Dict[str, Any]:
		with self.lock:
			for r in self._new_lines("client.jsonl"):
				run, proto = r.get("run"), r.get("proto")
				if not run or not proto:
					continue
				self.run_proto[run] = proto
				st = self.streams.get(proto)
				if st is None:
					st = self.streams[proto] = Stream(run, proto)
				event = r.get("event")
				if event == "start":
					st.run, st.error = run, None  # a new connection
				elif event == "sent":
					st.sent += 1
				elif event == "report" and r.get("seq") is not None:
					st.verdict(run, r["seq"], r.get("verdict", "?"))
				elif event == "no_report" and r.get("seq") is not None:
					st.verdict(run, r["seq"], "NO REPORT")
				elif event == "send_error" and run == st.run:
					st.error = r.get("error")
					st.cuts += 1
			for r in self._new_lines("server.jsonl"):
				st = self.streams.get(self.run_proto.get(r.get("run", ""), ""))
				if st and r.get("event") == "recv" and r.get("verdict") == "GOOD":
					try:
						st.arrived((r["recv_at"] - r["sent_at"]) * 1000)
					except (KeyError, TypeError):
						pass
			return {proto: st.summary() for proto, st in self.streams.items()}


class Panel:
	def __init__(self, router: str, port: int, log_dir: Optional[str]) -> None:
		self.link = cli.RouterLink(router, port, timeout=2.0)
		self.router = "%s:%d" % (router, port)
		self.log_dir = os.path.abspath(log_dir) if log_dir else None
		self.logs = LogWatcher(self.log_dir)

	def ask(self, payload: Dict[str, Any]) -> Tuple[Optional[Dict[str, Any]], Optional[str], float]:
		try:
			reply, rtt = self.link.request(payload)
			return reply, None, rtt
		except cli.LinkError as exc:
			return None, str(exc), 0.0

	def state(self) -> Dict[str, Any]:
		out: Dict[str, Any] = {"router": self.router, "time": time.time()}
		reply, error, rtt = self.ask({"cmd": "ping"})
		out["connected"] = reply is not None
		out["error"] = error
		if reply:
			out["mode"] = reply.get("mode")
			out["rtt_ms"] = round(rtt, 1)
			stats, _, _ = self.ask({"cmd": "stats"})
			if stats:
				out["counters"] = stats.get("stats", {})
				out["settings"] = stats.get("settings", {})
			held, _, _ = self.ask({"cmd": "list"})
			out["held"] = (held or {}).get("packets", [])
		out["streams"] = self.logs.update()
		out["log_dir"] = self.log_dir
		out["log_files"] = []
		if self.log_dir:
			for name, text in cli.LOG_FILES:
				path = os.path.join(self.log_dir, name)
				if os.path.exists(path):
					out["log_files"].append({"name": name, "path": path, "kb": round(os.path.getsize(path) / 1000, 1), "what": text})
			out["compare"] = "python analysis/compare.py --client {0}/client.jsonl --server {0}/server.jsonl --router {0}/router.jsonl --out results/".format(self.log_dir)
		return out

	def run(self, lines: List[str]) -> List[Dict[str, Any]]:
		"""Send CLI-style command lines in order; stop at the first one that fails."""
		results = []
		for line in lines:
			entry: Dict[str, Any] = {"line": line}
			try:
				parsed = cli.parse_command(line)
			except cli.UsageError as exc:
				entry.update(ok=False, error=str(exc))
				results.append(entry)
				break
			if parsed.confirm:  # `quit` would stop the router; not offered here
				entry.update(ok=False, error="stopping the router is not available from the control panel")
				results.append(entry)
				break
			reply, error, rtt = self.ask(parsed.request)
			if reply is None:
				entry.update(ok=False, error=error)
			elif reply.get("ok") is True:
				entry.update(ok=True, ms=round(rtt, 1), summary=cli.reply_summary(parsed.request, reply) or "ok")
			else:
				entry.update(ok=False, error="router says: %s" % reply.get("error", reply))
			results.append(entry)
			if not entry["ok"]:
				break
		return results


def make_handler(panel: Panel) -> type:
	page = (HERE / "index.html").read_bytes()

	class Handler(BaseHTTPRequestHandler):
		def log_message(self, *args: Any) -> None:  # keep the terminal quiet
			pass

		def _send(self, code: int, body: bytes, kind: str) -> None:
			self.send_response(code)
			self.send_header("Content-Type", kind)
			self.send_header("Content-Length", str(len(body)))
			self.send_header("Cache-Control", "no-store")
			self.end_headers()
			self.wfile.write(body)

		def _json(self, data: Any, code: int = 200) -> None:
			self._send(code, json.dumps(data).encode(), "application/json")

		def do_GET(self) -> None:
			if self.path in ("/", "/index.html"):
				self._send(200, page, "text/html; charset=utf-8")
			elif self.path == "/api/state":
				self._json(panel.state())
			else:
				self._send(404, b"not found", "text/plain")

		def do_POST(self) -> None:
			if self.path != "/api/do":
				self._send(404, b"not found", "text/plain")
				return
			# Only this page may send commands: a browser adds Origin on cross-site posts.
			origin = self.headers.get("Origin")
			if origin and origin.rstrip("/") not in ("http://%s" % self.headers.get("Host", ""),):
				self._json({"error": "commands are only accepted from the control panel page"}, 403)
				return
			try:
				body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", "0") or 0)))
				lines = [str(x) for x in body["commands"]][:10]
			except (ValueError, KeyError, TypeError):
				self._json({"error": "expected {\"commands\": [\"loss 20\", ...]}"}, 400)
				return
			self._json({"results": panel.run(lines)})

	return Handler


def main(argv: Optional[List[str]] = None) -> int:
	p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
	p.add_argument("--router", default=cli.DEFAULT_HOST, help="router control address (default %(default)s)")
	p.add_argument("--router-port", type=int, default=cli.DEFAULT_PORT)
	p.add_argument("--logs", default=os.environ.get("CHAOS_LOGS"), help="folder with this run's client/server/router logs")
	p.add_argument("--host", default="127.0.0.1", help="address the page is served on (default %(default)s: this computer only)")
	p.add_argument("--port", type=int, default=8080)
	a = p.parse_args(argv)
	panel = Panel(a.router, a.router_port, a.logs)
	server = ThreadingHTTPServer((a.host, a.port), make_handler(panel))
	print("Chaos Router control panel: open http://%s:%d in a web browser" % (a.host, a.port), flush=True)
	try:
		server.serve_forever()
	except KeyboardInterrupt:
		pass
	return 0


if __name__ == "__main__":
	raise SystemExit(main())
