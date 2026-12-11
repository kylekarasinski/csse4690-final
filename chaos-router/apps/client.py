from __future__ import annotations

import argparse
import hashlib
import json
import socket
import time
import uuid
from typing import Any


def make_message(run_id: str, sequence: int, body: str) -> dict[str, Any]:
	encoded_body = body.encode("utf-8")
	return {
		"run_id": run_id,
		"seq": sequence,
		"sent_at": time.time(),
		"body": body,
		"hash": hashlib.sha256(encoded_body).hexdigest(),
	}


def _address(value: str) -> tuple[str, int]:
	host, port = value.rsplit(":", 1)
	return host, int(port)


def run_client(protocol: str, target: tuple[str, int], report: tuple[str, int], count: int = 20, rate: float = 10, settle: float = 0.5, body: str = "router test") -> dict[str, Any]:
	if protocol not in {"udp", "tcp"}:
		raise ValueError("protocol must be udp or tcp")
	if count < 1 or rate < 0 or settle < 0:
		raise ValueError("count must be positive; rate and settle must be non-negative")
	run_id = uuid.uuid4().hex
	interval = 1 / rate if rate else 0
	if protocol == "udp":
		with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as connection:
			for sequence in range(count):
				message = make_message(run_id, sequence, body)
				connection.sendto(json.dumps(message).encode("utf-8"), target)
				if interval:
					time.sleep(interval)
	else:
		with socket.create_connection(target) as connection:
			for sequence in range(count):
				message = make_message(run_id, sequence, body)
				connection.sendall((json.dumps(message) + "\n").encode("utf-8"))
				if interval:
					time.sleep(interval)
			connection.shutdown(socket.SHUT_WR)
			with connection.makefile("rb") as stream:
				ack = json.loads(stream.readline())
			if ack.get("received") != count:
				raise RuntimeError(f"TCP server acknowledged {ack.get('received')} of {count} messages")
	if settle:
		time.sleep(settle)
	with socket.create_connection(report) as connection:
		connection.sendall((json.dumps({"cmd": "report", "run_id": run_id, "count": count}) + "\n").encode("utf-8"))
		with connection.makefile("rb") as stream:
			return json.loads(stream.readline())


def main() -> None:
	parser = argparse.ArgumentParser(description="Send hashed UDP datagrams or TCP lines through the chaos router")
	parser.add_argument("--protocol", choices=("udp", "tcp"), default="udp")
	parser.add_argument("--target", default="10.0.2.2:9001", help="Data server IPv4 address and port")
	parser.add_argument("--report", required=True, help="Management report server IPv4 address and port")
	parser.add_argument("--count", type=int, default=20)
	parser.add_argument("--rate", type=float, default=10, help="Messages per second; zero sends as fast as possible")
	parser.add_argument("--settle", type=float, default=0.5)
	parser.add_argument("--body", default="router test")
	args = parser.parse_args()
	result = run_client(args.protocol, _address(args.target), _address(args.report), args.count, args.rate, args.settle, args.body)
	print(json.dumps(result, indent=2, sort_keys=True))


if __name__ == "__main__":
	main()
