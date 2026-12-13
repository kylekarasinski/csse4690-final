import contextlib
import io
import json
import signal
import socket
import sys
import tempfile
import threading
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


if __name__ == "__main__":
	unittest.main()