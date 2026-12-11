from __future__ import annotations

import argparse
import hashlib
import json
import socket
import threading
import time
from collections.abc import Callable
from typing import Any


class ChaosTestServer:
	"""Receives UDP/TCP messages and reports verification on a separate TCP port."""

	def __init__(self, data_host: str = "0.0.0.0", data_port: int = 9001, report_host: str = "0.0.0.0", report_port: int = 9002) -> None:
		self.data_host = data_host
		self.data_port = data_port
		self.report_host = report_host
		self.report_port = report_port
		self._lock = threading.Lock()
		self._results: dict[str, dict[int, dict[str, Any]]] = {}
		self._stopping = threading.Event()
		self._sockets: list[socket.socket] = []
		self._threads: list[threading.Thread] = []

	def start(self) -> None:
		udp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
		udp.bind((self.data_host, self.data_port))
		self.data_port = udp.getsockname()[1]
		tcp = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
		tcp.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
		tcp.bind((self.data_host, self.data_port))
		tcp.listen()
		report = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
		report.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
		report.bind((self.report_host, self.report_port))
		report.listen()
		for listener in (udp, tcp, report):
			listener.settimeout(0.2)
		self._sockets = [udp, tcp, report]
		self.report_port = report.getsockname()[1]
		self._threads = [
			threading.Thread(target=self._udp_loop, args=(udp,), daemon=True),
			threading.Thread(target=self._accept_loop, args=(tcp, self._tcp_client), daemon=True),
			threading.Thread(target=self._accept_loop, args=(report, self._report_client), daemon=True),
		]
		for thread in self._threads:
			thread.start()

	def close(self) -> None:
		self._stopping.set()
		for listener in self._sockets:
			listener.close()
		for thread in self._threads:
			thread.join(timeout=1)

	def _record(self, message: dict[str, Any]) -> None:
		run_id = str(message["run_id"])
		sequence = int(message["seq"])
		body = str(message["body"])
		actual_hash = hashlib.sha256(body.encode("utf-8")).hexdigest()
		status = "GOOD" if actual_hash == message.get("hash") else "BAD"
		result = {"seq": sequence, "status": status, "received_at": time.time(), "sent_at": message.get("sent_at")}
		with self._lock:
			self._results.setdefault(run_id, {})[sequence] = result

	def _udp_loop(self, listener: socket.socket) -> None:
		while not self._stopping.is_set():
			try:
				payload, _peer = listener.recvfrom(65535)
			except (TimeoutError, socket.timeout):
				continue
			except OSError:
				return
			try:
				self._record(json.loads(payload))
			except (json.JSONDecodeError, KeyError, TypeError, ValueError):
				continue

	def _accept_loop(self, listener: socket.socket, handler: Callable[[socket.socket], None]) -> None:
		while not self._stopping.is_set():
			try:
				connection, _peer = listener.accept()
			except (TimeoutError, socket.timeout):
				continue
			except OSError:
				return
			threading.Thread(target=handler, args=(connection,), daemon=True).start()

	def _tcp_client(self, connection: socket.socket) -> None:
		received = 0
		with connection:
			with connection.makefile("rb") as stream:
				for line in stream:
					try:
						self._record(json.loads(line))
						received += 1
					except (json.JSONDecodeError, KeyError, TypeError, ValueError):
						continue
			connection.sendall((json.dumps({"received": received}) + "\n").encode("utf-8"))

	def _report_client(self, connection: socket.socket) -> None:
		with connection:
			with connection.makefile("rwb") as stream:
				try:
					request = json.loads(stream.readline())
					if request.get("cmd") != "report":
						raise ValueError("unknown report command")
					response = self._build_report(str(request["run_id"]), int(request["count"]))
				except (json.JSONDecodeError, KeyError, TypeError, ValueError) as exc:
					response = {"error": str(exc)}
				stream.write((json.dumps(response) + "\n").encode("utf-8"))
				stream.flush()

	def _build_report(self, run_id: str, count: int) -> dict[str, Any]:
		if count < 0:
			raise ValueError("count must be non-negative")
		with self._lock:
			results = dict(self._results.get(run_id, {}))
			self._results.pop(run_id, None)
		statuses = [results.get(sequence, {"seq": sequence, "status": "NO REPORT"}) for sequence in range(count)]
		return {
			"run_id": run_id,
			"sent": count,
			"received": len(results),
			"good": sum(item["status"] == "GOOD" for item in statuses),
			"bad": sum(item["status"] == "BAD" for item in statuses),
			"missing": sum(item["status"] == "NO REPORT" for item in statuses),
			"messages": statuses,
		}


def main() -> None:
	parser = argparse.ArgumentParser(description="Receive and verify chaos-router UDP/TCP test messages")
	parser.add_argument("--data-host", default="0.0.0.0")
	parser.add_argument("--data-port", type=int, default=9001)
	parser.add_argument("--report-host", default="0.0.0.0", help="Bind to the separate management network interface")
	parser.add_argument("--report-port", type=int, default=9002)
	args = parser.parse_args()
	server = ChaosTestServer(args.data_host, args.data_port, args.report_host, args.report_port)
	server.start()
	print(f"Data UDP/TCP {args.data_host}:{server.data_port}; report TCP {args.report_host}:{server.report_port}", flush=True)
	try:
		while True:
			time.sleep(1)
	finally:
		server.close()


if __name__ == "__main__":
	main()
