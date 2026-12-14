import contextlib
import io
import json
import os
import random
import signal
import socket
import sys
import tempfile
import threading
import time
import unittest
from importlib.util import find_spec
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from apps.client import Client
from apps.server import Server
from router.chaos import PacketScheduler, make_callback, run
from router.control import ControlServer
from router.log import RouterLog
from router.corrupt import apply_corruption, flip_bits, plan_corruption, rewrite_bytes
from router.effects import link_schedule
from router.reorder import ReorderBuffer, release
from router.state import RouterState


class FakePacket:
	"""Stand-in for a NetfilterQueue packet that records which verdict methods were called."""

	def __init__(self) -> None:
		self.accepted = False
		self.dropped = False
		self.retained = False
		# 2048 is 0x0800, the EtherType for IPv4.
		self.hw_protocol = 2048
		try:
			from scapy.layers.inet import IP, UDP
			self.payload = bytes(IP(src="10.0.1.2", dst="10.0.2.2") / UDP(sport=41000, dport=5000) / b"test")
		except ImportError:
			self.payload = b"test"

	def accept(self) -> None:
		self.accepted = True

	def drop(self) -> None:
		self.dropped = True

	def retain(self) -> None:
		self.retained = True

	def get_payload_len(self) -> int:
		# Fixed length so tests can assert on the logged "length" field.
		return 4

	def get_payload(self) -> bytes:
		return self.payload

	def set_payload(self, payload: bytes) -> None:
		self.payload = payload


class RawBytesPacket:
	"""Minimal packet wrapping raw IP bytes, for tests that inspect the rewritten bytes."""

	def __init__(self, data: bytes) -> None:
		self.data = data

	def get_payload(self) -> bytes:
		return self.data

	def set_payload(self, data: bytes) -> None:
		self.data = bytes(data)


class OrderedFakePacket(FakePacket):
	"""FakePacket that appends its name to a shared list when accepted, to check release order."""

	def __init__(self, name: str, accepted_order: list) -> None:
		super().__init__()
		self.name = name
		self.accepted_order = accepted_order

	def accept(self) -> None:
		super().accept()
		self.accepted_order.append(self.name)


class FakeScheduler:
	"""Records schedule() calls instead of delaying, so callback tests run instantly with no thread."""

	def __init__(self) -> None:
		self.scheduled = []

	def schedule(self, packet, delay_seconds: float, seen: int) -> None:
		# Mirrors the real scheduler, which retains the packet before queueing it.
		packet.retain()
		self.scheduled.append((packet, delay_seconds, seen))


class FakeQueue:
	"""Stand-in for NetfilterQueue that makes run()'s main loop execute exactly once."""

	def __init__(self, signal_handlers) -> None:
		# Handlers captured from the patched signal.signal (see the run() test below).
		self.signal_handlers = signal_handlers
		self.bind_args = None
		# Starts True so the test can prove run() switched it to non-blocking.
		self.blocking = True
		self.run_calls = 0
		self.unbound = False
		# A pipe with one byte in it stands in for the netlink socket, so
		# run()'s select() sees a packet waiting and calls queue.run().
		self._read_fd, self._write_fd = os.pipe()
		os.write(self._write_fd, b"x")

	def get_fd(self) -> int:
		return self._read_fd

	def bind(self, queue_num, callback, max_len=1024) -> None:
		# Signature matches the real binding's bind(queue_num, callback, max_len=...).
		self.bind_args = (queue_num, callback, max_len)

	def run(self, block=False) -> None:
		self.blocking = block
		self.run_calls += 1
		# Simulate SIGTERM arriving during the first poll so run()'s
		# `while not stopping.is_set()` loop exits after one iteration.
		self.signal_handlers[signal.SIGTERM](signal.SIGTERM, None)

	def unbind(self) -> None:
		self.unbound = True
		os.close(self._read_fd)
		os.close(self._write_fd)


class ChaosRouterTests(unittest.TestCase):
	@unittest.skipUnless(find_spec("scapy"), "Scapy is required for packet rewrite tests")
	def test_tcp_resize_tracks_sequences_retransmissions_and_acks(self) -> None:
		from scapy.layers.inet import IP, TCP
		from router.packet import TCPResizeTracker

		class RawPacket:
			def __init__(self, value) -> None:
				self.data = bytes(value)

			def get_payload(self) -> bytes:
				return self.data

			def set_payload(self, value: bytes) -> None:
				self.data = bytes(value)

		def make_packet(source, source_port, destination, destination_port, sequence, acknowledgement, flags, payload=b""):
			return RawPacket(IP(src=source, dst=destination) / TCP(sport=source_port, dport=destination_port, seq=sequence, ack=acknowledgement, flags=flags) / payload)

		for replacement, expected_delta in ((b"abcdefghij", 4), (b"abc", -3)):
			with self.subTest(replacement=replacement):
				tracker = TCPResizeTracker()
				tracker.rewrite_packet(make_packet("10.0.1.2", 41000, "10.0.2.2", 5000, 100, 0, "S"))
				tracker.rewrite_packet(make_packet("10.0.2.2", 5000, "10.0.1.2", 41000, 700, 101, "SA"))
				tracker.rewrite_packet(make_packet("10.0.1.2", 41000, "10.0.2.2", 5000, 101, 701, "A"))
				edited = make_packet("10.0.1.2", 41000, "10.0.2.2", 5000, 101, 701, "PA", b"abcdef")
				self.assertEqual(tracker.edit_packet(edited, replacement, True), expected_delta)
				edited_sequence = int(IP(edited.data)[TCP].seq)
				tracker.rewrite_packet(edited)
				self.assertEqual(int(IP(edited.data)[TCP].seq), edited_sequence)
				later = make_packet("10.0.1.2", 41000, "10.0.2.2", 5000, 107, 701, "PA", b"next")
				tracker.rewrite_packet(later)
				self.assertEqual(int(IP(later.data)[TCP].seq), 107 + expected_delta)
				retransmit = make_packet("10.0.1.2", 41000, "10.0.2.2", 5000, 101, 701, "PA", b"abcdef")
				tracker.rewrite_packet(retransmit)
				self.assertEqual(bytes(IP(retransmit.data)[TCP].payload), replacement)
				ack = make_packet("10.0.2.2", 5000, "10.0.1.2", 41000, 701, 101 + len(replacement), "A")
				tracker.rewrite_packet(ack)
				self.assertEqual(int(IP(ack.data)[TCP].ack), 107)

	@unittest.skipUnless(find_spec("scapy"), "Scapy is required for packet rewrite tests")
	def test_tcp_resize_rejects_negotiated_sack_and_timestamps(self) -> None:
		from scapy.layers.inet import IP, TCP
		from router.packet import TCPResizeTracker

		class RawPacket:
			def __init__(self, value) -> None:
				self.data = bytes(value)

			def get_payload(self) -> bytes:
				return self.data

			def set_payload(self, value: bytes) -> None:
				self.data = bytes(value)

		def make_packet(source, source_port, destination, destination_port, sequence, acknowledgement, flags, options=(), payload=b""):
			return RawPacket(IP(src=source, dst=destination) / TCP(sport=source_port, dport=destination_port, seq=sequence, ack=acknowledgement, flags=flags, options=list(options)) / payload)

		for option, expected in (("SAckOK", "SACK"), ("Timestamp", "timestamps")):
			with self.subTest(option=option):
				tracker = TCPResizeTracker()
				tracker.rewrite_packet(make_packet("10.0.1.2", 41000, "10.0.2.2", 5000, 100, 0, "S", ((option, b""),)))
				tracker.rewrite_packet(make_packet("10.0.2.2", 5000, "10.0.1.2", 41000, 700, 101, "SA", ((option, b""),)))
				data = make_packet("10.0.1.2", 41000, "10.0.2.2", 5000, 101, 701, "PA", payload=b"data")
				with self.assertRaisesRegex(ValueError, expected):
					tracker.edit_packet(data, b"longer data", True)

	@unittest.skipUnless(find_spec("scapy"), "Scapy is required for packet rewrite tests")
	def test_tcp_same_length_edit_allows_reverse_direction(self) -> None:
		from scapy.layers.inet import IP, TCP
		from router.packet import TCPResizeTracker

		class RawPacket:
			def __init__(self, value) -> None:
				self.data = bytes(value)

			def get_payload(self) -> bytes:
				return self.data

			def set_payload(self, value: bytes) -> None:
				self.data = bytes(value)

		packet = RawPacket(IP(src="10.0.2.2", dst="10.0.1.2") / TCP(sport=5000, dport=41000, seq=701, ack=101, flags="PA") / b"reply")
		self.assertEqual(TCPResizeTracker().edit_packet(packet, b"REPLY", False), 0)
		self.assertEqual(bytes(IP(packet.data)[TCP].payload), b"REPLY")

	@unittest.skipUnless(find_spec("scapy"), "Scapy is required for packet rewrite tests")
	def test_udp_edit_rebuilds_length_and_can_break_checksum(self) -> None:
		from scapy.layers.inet import IP, UDP
		from router.packet import edit_udp_payload

		class RawPacket:
			def __init__(self, value) -> None:
				self.data = bytes(value)

			def get_payload(self) -> bytes:
				return self.data

			def set_payload(self, value: bytes) -> None:
				self.data = bytes(value)

		original = RawPacket(IP(src="10.0.1.2", dst="10.0.2.2") / UDP(sport=41000, dport=5000) / b"old")
		fixed = RawPacket(original.data)
		broken = RawPacket(original.data)
		edit_udp_payload(fixed, b"replacement", "fix")
		edit_udp_payload(broken, b"replacement", "break")
		fixed_packet = IP(fixed.data)
		broken_packet = IP(broken.data)
		self.assertEqual(bytes(fixed_packet[UDP].payload), b"replacement")
		self.assertEqual(fixed_packet[UDP].len, len(b"replacement") + 8)
		self.assertNotEqual(fixed_packet[UDP].chksum, broken_packet[UDP].chksum)

	def test_pass_callback_accepts_and_counts_packet(self) -> None:
		# Default settings (no loss, no delay): the packet is accepted immediately.
		state = RouterState()
		packet = FakePacket()
		# Temp dir keeps the log file out of the real filesystem and auto-cleans.
		with tempfile.TemporaryDirectory() as directory:
			callback = make_callback(state, FakeScheduler(), RouterLog(str(Path(directory) / "router.jsonl")))
			callback(packet)

			self.assertTrue(packet.accepted)
			self.assertEqual(state.stats()["seen"], 1)
			self.assertEqual(state.stats()["passed"], 1)

	def test_loss_decision_drops_packet(self) -> None:
		state = RouterState()
		state.update_settings({"loss": 1})
		packet = FakePacket()
		with tempfile.TemporaryDirectory() as directory:
			callback = make_callback(state, FakeScheduler(), RouterLog(str(Path(directory) / "router.jsonl")))
			# Pin the RNG so the outcome is deterministic: 0.5 < loss(1.0) means "drop".
			# (This patches random.random process-wide for the duration of the block.)
			with patch("router.effects.random.random", return_value=0.5):
				callback(packet)

		self.assertTrue(packet.dropped)
		self.assertEqual(state.stats()["dropped"], 1)

	def test_drop_count_only_consumed_by_matching_packets(self) -> None:
		state = RouterState()
		state.set_filter(protocol="udp", port=5000)
		state.set_drop(count=1)
		packets = [FakePacket(), FakePacket()]
		with tempfile.TemporaryDirectory() as directory:
			callback = make_callback(state, FakeScheduler(), RouterLog(str(Path(directory) / "router.jsonl")))
			with patch("router.chaos.packet_details", side_effect=[
				{"protocol": "tcp", "src_port": 4000, "dst_port": 5000},
				{"protocol": "udp", "src_port": 4000, "dst_port": 5000},
			]):
				callback(packets[0])
				callback(packets[1])

		self.assertTrue(packets[0].accepted)
		self.assertTrue(packets[1].dropped)
		self.assertEqual(state.stats()["dropped"], 1)

	def test_held_packet_limit_passes_overflow(self) -> None:
		state = RouterState(max_held_packets=1)
		state.set_intercept(True)
		packets = [FakePacket(), FakePacket()]
		with tempfile.TemporaryDirectory() as directory:
			callback = make_callback(state, FakeScheduler(), RouterLog(str(Path(directory) / "router.jsonl")))
			callback(packets[0])
			callback(packets[1])

		self.assertTrue(packets[0].retained)
		self.assertFalse(packets[0].accepted)
		self.assertFalse(packets[1].retained)
		self.assertTrue(packets[1].accepted)
		self.assertEqual(len(state.held_packets()), 1)
		self.assertEqual(state.stats()["passed"], 1)

	def test_udp_and_tcp_apps_report_hashed_messages(self) -> None:
		def free_port(kind: int) -> int:
			with socket.socket(socket.AF_INET, kind) as probe:
				probe.bind(("127.0.0.1", 0))
				return probe.getsockname()[1]

		udp_port, tcp_port, report_port = free_port(socket.SOCK_DGRAM), free_port(socket.SOCK_STREAM), free_port(socket.SOCK_STREAM)
		log_dir = tempfile.TemporaryDirectory()
		self.addCleanup(log_dir.cleanup)
		server_log = Path(log_dir.name) / "server.jsonl"
		server = Server(str(server_log))
		with contextlib.redirect_stdout(io.StringIO()):
			for target, port in ((server.udp_loop, udp_port), (server.tcp_loop, tcp_port), (server.report_loop, report_port)):
				threading.Thread(target=target, args=("127.0.0.1", port), daemon=True).start()
			# Wait for the report listener before starting clients.
			for _ in range(50):
				try:
					socket.create_connection(("127.0.0.1", report_port), timeout=0.1).close()
					break
				except OSError:
					threading.Event().wait(0.05)
			for protocol in ("udp", "tcp"):
				with self.subTest(protocol=protocol):
					args = SimpleNamespace(
						proto=protocol, server="127.0.0.1", udp_port=udp_port, tcp_port=tcp_port,
						report_server="127.0.0.1", report_port=report_port, count=3, rate=100,
						timeout=2.0, body_size=8, label="test", log=None, quiet=True,
					)
					client = Client(args)
					client.run_test()
					self.assertEqual(client.verdicts, {0: "GOOD", 1: "GOOD", 2: "GOOD"})

					# Server log: one "recv" record per message, keyed by "run", with
					# a "verdict" and a "recv_at" timestamp.
					records = [json.loads(line) for line in server_log.read_text(encoding="utf-8").splitlines()]
					received = [r for r in records if r.get("event") == "recv" and r.get("run") == client.run]
					self.assertEqual(sorted(r["seq"] for r in received), [0, 1, 2])
					for record in received:
						self.assertEqual(record["verdict"], "GOOD")
						self.assertIsInstance(record["recv_at"], float)

					# End-of-run summary from the server.
					summary = client.summary
					self.assertEqual(summary["run"], client.run)
					self.assertEqual(summary["received_good"], 3)
					self.assertEqual(summary["missing"], 0)
					self.assertEqual(summary["loss_pct"], 0.0)
					self.assertIsInstance(summary["jitter_ms"], float)

	def test_client_takes_runless_reports_only_for_its_own_protocol(self) -> None:
		# The server sends every report to every client. A report whose run id
		# was destroyed by corruption must not be claimed by the other protocol's client.
		args = SimpleNamespace(proto="tcp", label="demo", log=None, quiet=True)
		client = Client(args)
		self.assertTrue(client.owns({"type": "report", "run": client.run, "proto": "tcp", "seq": 1}))
		self.assertTrue(client.owns({"type": "report", "run": None, "proto": "tcp", "seq": 1}))
		self.assertFalse(client.owns({"type": "report", "run": None, "proto": "udp", "seq": 1}))
		self.assertFalse(client.owns({"type": "report", "run": "udp-000000-abcd", "proto": "udp", "seq": 1}))

	def test_jitter_is_included_in_delay_decision(self) -> None:
		state = RouterState()
		state.update_settings({"delay_ms": 20, "jitter_ms": 10})

		# random() = 0.5 is above loss (0.0), so the packet isn't dropped.
		# uniform() is pinned to +5 ms of jitter, so the expected delay is
		# (20 + 5) ms = 0.025 s.
		with (patch("router.effects.random.random", return_value=0.5), patch("router.effects.random.uniform", return_value=5)):
			delay = state.decide()

		self.assertEqual(delay, 0.025)

	def test_delay_decision_retains_without_blocking_callback(self) -> None:
		state = RouterState()
		state.update_settings({"delay_ms": 50})
		scheduler = FakeScheduler()
		packet = FakePacket()
		with tempfile.TemporaryDirectory() as directory:
			callback = make_callback(state, scheduler, RouterLog(str(Path(directory) / "router.jsonl")))
			callback(packet)

		# The callback must return without a verdict: the packet is held (retained)
		# and handed to the scheduler, which accepts it later.
		self.assertTrue(packet.retained)
		self.assertFalse(packet.accepted)
		# Scheduled with (packet, delay in seconds, "seen" number 1).
		self.assertEqual(scheduler.scheduled, [(packet, 0.05, 1)])
		self.assertEqual(state.stats()["delayed"], 1)

	def test_reorder_releases_held_packet_after_gap(self) -> None:
		state = RouterState()
		state.update_settings({"reorder": 1, "reorder_gap": 2})
		accepted_order: list = []
		packets = [OrderedFakePacket(name, accepted_order) for name in ("p1", "p2", "p3")]
		with tempfile.TemporaryDirectory() as directory:
			path = Path(directory) / "router.jsonl"
			callback = make_callback(state, FakeScheduler(), RouterLog(str(path)), reorder_buffer=ReorderBuffer())
			# Hold back only the first packet; the next two pass normally.
			with patch("router.state.should_reorder", side_effect=[True, False, False]):
				for packet in packets:
					callback(packet)
			records = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]

		# p1 waits for two later packets, so it arrives last.
		self.assertEqual(accepted_order, ["p2", "p3", "p1"])
		self.assertTrue(packets[0].retained)
		self.assertEqual(state.stats()["reordered"], 1)
		self.assertEqual(state.stats()["passed"], 3)
		# Logged as "reordered" on arrival and "passed" with delay_ms on release,
		# the same pattern as delayed packets, so compare.py counts it once.
		self.assertEqual(records[0]["action"], "reordered")
		self.assertEqual(records[-1]["action"], "passed")
		self.assertIsNotNone(records[-1]["delay_ms"])

	def test_reorder_timeout_releases_packet_when_traffic_stops(self) -> None:
		buffer = ReorderBuffer()
		packet = FakePacket()
		buffer.hold(packet, seen=1, gap=5, timeout_seconds=0)
		# No later packets arrive, but the zero timeout has already passed.
		due = buffer.expired()

		self.assertEqual([entry.packet for entry in due], [packet])
		self.assertEqual(len(buffer), 0)

	def test_reorder_settings_are_validated_and_labelled(self) -> None:
		state = RouterState()
		# Tuning knobs with non-zero defaults must not make the mode look active.
		self.assertEqual(state.mode(), "pass")
		for bad in ({"reorder": 1.5}, {"reorder_gap": 0}, {"reorder_gap": 1.5}):
			with self.subTest(bad=bad), self.assertRaises(ValueError):
				state.update_settings(bad)
		state.update_settings({"reorder": 0.2, "reorder_gap": 3})
		self.assertEqual(state.mode(), "reorder")

	def test_reorder_control_command_and_pass_releases_held(self) -> None:
		state = RouterState()
		buffer = ReorderBuffer()
		packet = FakePacket()
		buffer.hold(packet, seen=1, gap=5, timeout_seconds=60)
		server = ControlServer(("127.0.0.1", 0), state, RouterLog(None), reorder_buffer=buffer)
		thread = threading.Thread(target=server.serve_forever)
		thread.start()
		try:
			with socket.create_connection(server.server_address) as connection:
				stream = connection.makefile("rwb")
				replies = []
				for request in ({"cmd": "reorder", "value": 20}, {"cmd": "pass"}):
					stream.write((json.dumps(request) + "\n").encode())
					stream.flush()
					replies.append(json.loads(stream.readline()))
		finally:
			server.shutdown()
			server.server_close()
			thread.join()

		# Sent as a percent (20), stored as a fraction (0.2) before pass reset it.
		self.assertEqual(replies[0]["mode"], "reorder")
		self.assertEqual(replies[1]["released"], 1)
		self.assertTrue(packet.accepted)
		self.assertEqual(state.settings()["reorder"], 0)

	def test_flip_bits_changes_exactly_the_requested_bits(self) -> None:
		original = b"router test"
		for count in (1, 3, 8):
			with self.subTest(count=count):
				flipped = flip_bits(original, count, random.Random(7))
				changed = sum(bin(a ^ b).count("1") for a, b in zip(original, flipped))
				self.assertEqual(len(flipped), len(original))
				self.assertEqual(changed, count)
		# Asking for more bits than exist flips every bit.
		self.assertEqual(flip_bits(b"\x00", 50, random.Random(7)), b"\xff")

	def test_rewrite_bytes_and_corruption_validation(self) -> None:
		self.assertEqual(rewrite_bytes(b"a router, a router", b"router", b"ROUTER"), b"a ROUTER, a ROUTER")
		state = RouterState()
		for mode, old, new in (("scramble", b"", b""), ("rewrite", b"", b""), ("rewrite", b"abc", b"abcd")):
			with self.subTest(mode=mode, old=old, new=new), self.assertRaises(ValueError):
				state.set_corruption(mode, old, new)
		# A failed command leaves the previous mode in place.
		self.assertEqual(state.corruption(), ("flip", b"", b""))
		for bad in ({"corrupt": 2}, {"corrupt_bits": 0}):
			with self.subTest(bad=bad), self.assertRaises(ValueError):
				state.update_settings(bad)

	@unittest.skipUnless(find_spec("scapy"), "Scapy is required for packet rewrite tests")
	def test_flip_keeps_valid_checksum_and_flip_bad_breaks_it(self) -> None:
		from scapy.layers.inet import IP, TCP, UDP

		def checksum_valid(raw: bytes, layer) -> bool:
			# Rebuild the packet with the checksum cleared, so Scapy recomputes
			# it, and compare with the checksum actually on the packet.
			packet = IP(raw)
			sent = packet[layer].chksum
			del packet[layer].chksum
			return IP(bytes(packet))[layer].chksum == sent

		original_payload = b"router test payload"
		for layer, header in ((UDP, UDP(sport=41000, dport=5000)), (TCP, TCP(sport=41000, dport=5000, flags="PA", seq=1000))):
			for mode, expect_valid in (("flip", True), ("flip-bad", False)):
				with self.subTest(layer=layer.__name__, mode=mode):
					packet = RawBytesPacket(bytes(IP(src="10.0.1.2", dst="10.0.2.2") / header / original_payload))
					planned = plan_corruption(packet, mode, bits=2)
					apply_corruption(packet, mode, planned)
					self.assertEqual(bytes(IP(packet.data)[layer].payload), planned)
					self.assertNotEqual(planned, original_payload)
					self.assertEqual(checksum_valid(packet.data, layer), expect_valid)

	@unittest.skipUnless(find_spec("scapy"), "Scapy is required for packet rewrite tests")
	def test_corrupt_callback_logs_readable_seq_then_corrupts(self) -> None:
		from scapy.layers.inet import IP, UDP

		state = RouterState()
		state.set_corruption("rewrite", b'"seq": 7', b'"seq": 8')
		state.update_settings({"corrupt": 1})
		packet = FakePacket()
		packet.payload = bytes(IP(src="10.0.1.2", dst="10.0.2.2") / UDP(sport=41000, dport=5000) / b'{"run": "r1", "seq": 7}')
		with tempfile.TemporaryDirectory() as directory:
			path = Path(directory) / "router.jsonl"
			callback = make_callback(state, FakeScheduler(), RouterLog(str(path)))
			callback(packet)
			record = json.loads(path.read_text(encoding="utf-8").strip())

		# The log line was written before the change, so it holds the original seq.
		self.assertEqual(record["seqs"], [7])
		self.assertEqual(record["corrupt"], "rewrite")
		self.assertEqual(bytes(IP(packet.payload)[UDP].payload), b'{"run": "r1", "seq": 8}')
		self.assertTrue(packet.accepted)
		self.assertEqual(state.stats()["corrupted"], 1)

	def test_corrupt_control_command_sets_mode_and_rejects_bad_input(self) -> None:
		state = RouterState()
		server = ControlServer(("127.0.0.1", 0), state, RouterLog(None))
		thread = threading.Thread(target=server.serve_forever)
		thread.start()
		try:
			with socket.create_connection(server.server_address) as connection:
				stream = connection.makefile("rwb")
				replies = []
				for request in (
					{"cmd": "corrupt", "mode": "flip-bad", "value": 25},
					{"cmd": "corrupt", "mode": "rewrite", "old": "abc", "new": "abcd"},
					{"cmd": "corrupt", "mode": "flip", "value": 150},
				):
					stream.write((json.dumps(request) + "\n").encode())
					stream.flush()
					replies.append(json.loads(stream.readline()))
		finally:
			server.shutdown()
			server.server_close()
			thread.join()

		self.assertEqual(replies[0]["mode"], "corrupt")
		self.assertEqual(replies[0]["corruption"]["mode"], "flip-bad")
		self.assertFalse(replies[1]["ok"])
		self.assertFalse(replies[2]["ok"])
		# The rejected commands left the first setup unchanged.
		self.assertEqual(state.corruption()[0], "flip-bad")
		self.assertEqual(state.settings()["corrupt"], 0.25)

	def test_stall_holds_matching_packets_then_releases_in_order(self) -> None:
		state = RouterState()
		state.update_settings({"loss": 1})
		state.start_stall(60)
		stall_buffer = ReorderBuffer()
		accepted_order: list = []
		packets = [OrderedFakePacket(name, accepted_order) for name in ("p1", "p2", "p3")]
		with tempfile.TemporaryDirectory() as directory:
			path = Path(directory) / "router.jsonl"
			router_log = RouterLog(str(path))
			callback = make_callback(state, FakeScheduler(), router_log, stall_buffer=stall_buffer)
			for packet in packets:
				callback(packet)
			# Nothing passes during the stall, and loss=1 is not applied to stalled packets.
			self.assertEqual(accepted_order, [])
			self.assertEqual(state.stats()["stalled"], 3)
			self.assertEqual(state.stats()["dropped"], 0)
			self.assertEqual(state.mode(), "stall")
			release(stall_buffer.take_all(), state, router_log)
			records = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]

		self.assertEqual(accepted_order, ["p1", "p2", "p3"])
		self.assertEqual([record["action"] for record in records[:3]], ["stalled"] * 3)
		self.assertTrue(all(record["delay_ms"] is not None for record in records[3:]))

	def test_stall_window_ends_by_itself_and_rejects_bad_durations(self) -> None:
		state = RouterState()
		deadline = state.start_stall(0.01)
		self.assertEqual(state.stall_deadline(), deadline)
		time.sleep(0.02)
		self.assertIsNone(state.stall_deadline())
		self.assertEqual(state.mode(), "pass")
		for bad in (0, -1, float("nan"), float("inf"), True):
			with self.subTest(bad=bad), self.assertRaises(ValueError):
				state.start_stall(bad)

	def test_stall_control_command_and_pass_releases_stalled(self) -> None:
		state = RouterState()
		stall_buffer = ReorderBuffer()
		packet = FakePacket()
		server = ControlServer(("127.0.0.1", 0), state, RouterLog(None), stall_buffer=stall_buffer)
		thread = threading.Thread(target=server.serve_forever)
		thread.start()
		try:
			with socket.create_connection(server.server_address) as connection:
				stream = connection.makefile("rwb")
				replies = []
				for request in ({"cmd": "stall", "value": 30}, {"cmd": "stall", "value": "soon"}, {"cmd": "pass"}):
					if request["cmd"] == "pass":
						# Simulate a packet that arrived during the stall.
						stall_buffer.hold(packet, seen=1, gap=1, timeout_seconds=30)
					stream.write((json.dumps(request) + "\n").encode())
					stream.flush()
					replies.append(json.loads(stream.readline()))
		finally:
			server.shutdown()
			server.server_close()
			thread.join()

		self.assertEqual(replies[0]["mode"], "stall")
		self.assertFalse(replies[1]["ok"])
		self.assertEqual(replies[2]["released"], 1)
		self.assertTrue(packet.accepted)
		self.assertIsNone(state.stall_deadline())

	def test_link_schedule_caps_rate_and_drops_when_queue_is_full(self) -> None:
		# 1000 bytes at 8 kbps = 8000 bits / 8000 bits per second = 1 second on the link.
		self.assertEqual(link_schedule(now=10.0, link_free_at=0.0, size_bytes=1000, kbps=8, queue_limit_ms=1500), (1.0, 11.0))
		# A second packet arriving at the same moment waits for the first, then takes 1 s itself.
		self.assertEqual(link_schedule(now=10.0, link_free_at=11.0, size_bytes=1000, kbps=8, queue_limit_ms=1500), (2.0, 12.0))
		# A third would queue for 2 s, past the 1.5 s limit: the queue is full, so it is dropped.
		self.assertIsNone(link_schedule(now=10.0, link_free_at=12.0, size_bytes=1000, kbps=8, queue_limit_ms=1500))

	def test_bandwidth_callback_queues_in_order_and_drops_overflow(self) -> None:
		state = RouterState()
		# FakePacket is 4 bytes = 32 bits, so 0.032 kbps gives exactly 1 s per packet.
		state.update_settings({"bandwidth_kbps": 0.032, "bandwidth_queue_ms": 1500})
		scheduler = FakeScheduler()
		packets = [FakePacket(), FakePacket(), FakePacket()]
		with tempfile.TemporaryDirectory() as directory:
			path = Path(directory) / "router.jsonl"
			callback = make_callback(state, scheduler, RouterLog(str(path)))
			for packet in packets:
				callback(packet)
			records = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]

		# Packets 1 and 2 are scheduled about 1 s and 2 s out, in arrival order.
		self.assertEqual([entry[0] for entry in scheduler.scheduled], packets[:2])
		self.assertAlmostEqual(scheduler.scheduled[0][1], 1.0, places=2)
		self.assertAlmostEqual(scheduler.scheduled[1][1], 2.0, places=2)
		# Packet 3 would have queued for about 2 s, past the 1.5 s limit.
		self.assertTrue(packets[2].dropped)
		self.assertEqual(records[2]["reason"], "bandwidth")
		self.assertIn("bandwidth_ms", records[0])
		self.assertEqual(state.stats()["throttled"], 2)
		self.assertEqual(state.stats()["dropped"], 1)
		self.assertEqual(state.mode(), "bandwidth")

	def test_bandwidth_zero_means_no_cap(self) -> None:
		state = RouterState()
		self.assertEqual(state.bandwidth_wait(1500), 0.0)
		packet = FakePacket()
		callback = make_callback(state, FakeScheduler(), RouterLog(None))
		callback(packet)
		self.assertTrue(packet.accepted)
		self.assertEqual(state.stats()["throttled"], 0)
		self.assertEqual(state.mode(), "pass")

	def test_scheduler_releases_retained_packets_on_shutdown(self) -> None:
		state = RouterState()
		packet = FakePacket()
		with tempfile.TemporaryDirectory() as directory:
			# Real scheduler (with its worker thread). A 60 s delay would stall the
			# test if close() waited it out; close() must flush immediately instead.
			scheduler = PacketScheduler(state, RouterLog(str(Path(directory) / "router.jsonl")))
			scheduler.schedule(packet, 60, 1)
			scheduler.close()

		self.assertTrue(packet.retained)
		# Accepted despite the unexpired delay, and counted as passed.
		self.assertTrue(packet.accepted)
		self.assertEqual(state.stats()["passed"], 1)

	def test_run_uses_supported_bind_api_and_stops_cleanly(self) -> None:
		signal_handlers = {}
		queue = FakeQueue(signal_handlers)
		# Fake netfilterqueue module so the test needs neither the real binding nor root.
		module = SimpleNamespace(NetfilterQueue=lambda: queue)
		# Three patches in one block:
		# - sys.modules: makes run()'s lazy `from netfilterqueue import ...` get the fake.
		# - signal.signal: records handlers in a dict instead of installing them,
		#   so FakeQueue can "deliver" SIGTERM by calling the handler directly.
		# - redirect_stdout: silences the startup banner and final stats.
		with (patch.dict(sys.modules, {"netfilterqueue": module}), patch("router.chaos.signal.signal", side_effect=lambda signum, handler: signal_handlers.__setitem__(signum, handler)), contextlib.redirect_stdout(io.StringIO())):
			# log_path=None disables logging; control_port=0 lets the OS pick a free port.
			run(queue_num=3, queue_maxlen=64, log_path=None, control_host="127.0.0.1", control_port=0)

		# bind() received the queue number and max_len we passed in.
		self.assertEqual(queue.bind_args[0], 3)
		self.assertEqual(queue.bind_args[2], 64)
		# run() polls non-blockingly, ran the loop once, and unbound during cleanup.
		self.assertFalse(queue.blocking)
		self.assertEqual(queue.run_calls, 1)
		self.assertTrue(queue.unbound)

	def test_control_server_updates_effects_with_acknowledgment(self) -> None:
		state = RouterState()
		# Port 0 picks a free port; server_address holds the one actually bound.
		server = ControlServer(("127.0.0.1", 0), state)
		thread = threading.Thread(target=server.serve_forever)
		thread.start()
		try:
			with socket.create_connection(server.server_address) as connection:
				# Read/write file-like wrapper over the socket for line-based I/O.
				stream = connection.makefile("rwb")
				stream.write(b'{"cmd":"loss","value":20}\n')
				stream.flush()
				reply = json.loads(stream.readline())
		finally:
			# Always stop the server, even if an assertion-worthy error occurred,
			# so the non-daemon thread can't hang the test run.
			server.shutdown()
			server.server_close()
			thread.join()

		# The reply echoes the value as sent (20, a percent) and reports the active mode.
		self.assertEqual(reply["mode"], "loss")
		self.assertEqual(reply["value"], 20)
		# State stores loss as a fraction: 20% -> 0.2.
		self.assertEqual(state.settings()["loss"], 0.2)

	def test_intercept_list_show_release_drop_and_quit(self) -> None:
		state = RouterState()
		state.set_intercept(True)
		stop_event = threading.Event()
		with tempfile.TemporaryDirectory() as directory:
			server = ControlServer(("127.0.0.1", 0), state, RouterLog(str(Path(directory) / "router.jsonl")), stop_event)
			thread = threading.Thread(target=server.serve_forever)
			thread.start()
			packets = [FakePacket(), FakePacket(), FakePacket()]
			callback = make_callback(state, FakeScheduler(), RouterLog(None))
			try:
				for packet in packets:
					callback(packet)
				self.assertEqual(len(state.held_packets()), 3)
				with socket.create_connection(server.server_address) as connection:
					stream = connection.makefile("rwb")
					for request in (
						{"cmd": "list"},
						{"cmd": "show", "id": 1},
						{"cmd": "release", "id": 1},
						{"cmd": "drop", "id": 2},
						{"cmd": "release", "id": "all"},
						{"cmd": "stats"},
						{"cmd": "quit"},
					):
						stream.write((json.dumps(request) + "\n").encode())
						stream.flush()
						reply = json.loads(stream.readline())
						if request["cmd"] == "list":
							self.assertEqual(len(reply["packets"]), 3)
						if request["cmd"] == "show":
							self.assertEqual(reply["packet"]["seen"], 1)
						if request["cmd"] == "release" and request.get("id") != "all":
							self.assertEqual(reply["action"], "passed")
						if request["cmd"] == "drop":
							self.assertEqual(reply["action"], "dropped")
						if request["cmd"] == "release" and request.get("id") == "all":
							self.assertEqual(reply["released"], 1)
						if request["cmd"] == "stats":
							self.assertEqual(reply["stats"]["passed"], 2)
						if request["cmd"] == "quit":
							self.assertTrue(reply["stopping"])
			finally:
				server.shutdown()
				server.server_close()
				thread.join()

		self.assertTrue(packets[0].accepted)
		self.assertTrue(packets[1].dropped)
		self.assertTrue(packets[2].accepted)
		self.assertTrue(stop_event.is_set())
		self.assertEqual(state.held_packets(), [])
		self.assertEqual(state.stats()["passed"], 2)
		self.assertEqual(state.stats()["dropped"], 1)

	def test_packet_log_contains_action_and_length(self) -> None:
		with tempfile.TemporaryDirectory() as directory:
			path = Path(directory) / "router.jsonl"
			RouterLog(str(path)).write(FakePacket(), "passed")

			# One write produces one JSONL line.
			record = json.loads(path.read_text(encoding="utf-8").strip())

		self.assertEqual(record["action"], "passed")
		# Length comes from FakePacket.get_payload_len().
		self.assertEqual(record["length"], 4)
		self.assertEqual(record["hw_protocol"], 2048)
		self.assertTrue(record["time"].endswith("+00:00"))

	@unittest.skipUnless(find_spec("scapy"), "Scapy is required for packet rewrite tests")
	def test_reset_drops_next_tcp_packet_and_sends_rst_to_both_ends(self) -> None:
		from scapy.layers.inet import IP, TCP

		state = RouterState()
		state.arm_reset()
		self.assertEqual(state.mode(), "reset")
		sent: list[tuple[str, bytes]] = []
		udp = FakePacket()
		tcp = FakePacket()
		tcp.payload = bytes(IP(src="10.0.1.2", dst="10.0.2.2") / TCP(sport=41000, dport=5001, seq=1000, ack=5000, flags="PA") / b"data")
		later = FakePacket()
		later.payload = tcp.payload
		with tempfile.TemporaryDirectory() as directory:
			path = Path(directory) / "router.jsonl"
			callback = make_callback(state, FakeScheduler(), RouterLog(str(path)), inject=lambda dst, raw: sent.append((dst, raw)))
			callback(udp)    # not TCP: passes, reset stays armed
			callback(tcp)    # takes the reset
			callback(later)  # one-shot: passes
			records = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]

		self.assertTrue(udp.accepted)
		self.assertTrue(tcp.dropped)
		self.assertTrue(later.accepted)
		self.assertEqual([r["action"] for r in records], ["passed", "reset", "passed"])
		self.assertEqual(records[1]["rst_sent"], 2)
		self.assertEqual(state.stats()["reset"], 1)
		self.assertEqual(state.mode(), "pass")

		to_server, to_client = (IP(raw) for _, raw in sent)
		self.assertEqual([dst for dst, _ in sent], ["10.0.2.2", "10.0.1.2"])
		# Toward vm2: same direction as the dropped packet, at the seq vm2 expects next.
		self.assertEqual((to_server.src, to_server[TCP].sport, to_server[TCP].dport, to_server[TCP].seq), ("10.0.1.2", 41000, 5001, 1000))
		# Toward vm1: reversed, at the seq vm1 acknowledged.
		self.assertEqual((to_client.src, to_client[TCP].sport, to_client[TCP].dport, to_client[TCP].seq), ("10.0.2.2", 5001, 41000, 5000))
		for rst in (to_server, to_client):
			self.assertEqual(str(rst[TCP].flags), "R")
			self.assertEqual(len(rst[TCP].payload), 0)
			# Checksums are valid: rebuilding with them recomputed gives the same bytes.
			rebuilt = rst.copy()
			del rebuilt.chksum
			del rebuilt[TCP].chksum
			self.assertEqual(bytes(IP(bytes(rebuilt))), bytes(rst))

	@unittest.skipUnless(find_spec("scapy"), "Scapy is required for packet rewrite tests")
	def test_reset_respects_filter_and_skips_rst_and_bare_syn_ack(self) -> None:
		from scapy.layers.inet import IP, TCP
		from router.reset import build_resets

		# An RST is never answered; a SYN has no valid ACK, so only vm2 gets one.
		self.assertIsNone(build_resets(bytes(IP(src="10.0.1.2", dst="10.0.2.2") / TCP(flags="R"))))
		syn = build_resets(bytes(IP(src="10.0.1.2", dst="10.0.2.2") / TCP(sport=1, dport=2, seq=7, flags="S")))
		self.assertEqual([dst for dst, _ in syn], ["10.0.2.2"])

		state = RouterState()
		state.set_filter("tcp", 5001)
		state.arm_reset()
		other_port = FakePacket()
		other_port.payload = bytes(IP(src="10.0.1.2", dst="10.0.2.2") / TCP(sport=41000, dport=6000, seq=1, ack=1, flags="A"))
		sent: list = []
		callback = make_callback(state, FakeScheduler(), RouterLog(None), inject=lambda dst, raw: sent.append(dst))
		callback(other_port)
		self.assertTrue(other_port.accepted)
		self.assertEqual(sent, [])
		self.assertTrue(state.reset_armed())

	def test_reset_control_command_arms_and_pass_disarms(self) -> None:
		state = RouterState()
		server = ControlServer(("127.0.0.1", 0), state, RouterLog(None))
		thread = threading.Thread(target=server.serve_forever)
		thread.start()
		try:
			with socket.create_connection(server.server_address) as connection:
				stream = connection.makefile("rwb")
				replies = []
				for request in ({"cmd": "reset"}, {"cmd": "stats"}, {"cmd": "pass"}):
					stream.write((json.dumps(request) + "\n").encode())
					stream.flush()
					replies.append(json.loads(stream.readline()))
		finally:
			server.shutdown()
			server.server_close()
			thread.join()

		self.assertEqual(replies[0], {"ok": True, "mode": "reset", "armed": True})
		self.assertIn("reset", replies[1]["stats"])
		self.assertTrue(replies[2]["ok"])
		self.assertFalse(state.reset_armed())


if __name__ == "__main__":
	unittest.main()