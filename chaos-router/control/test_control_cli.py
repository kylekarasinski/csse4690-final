"""Tests for control/control_cli.py, run against the real router ControlServer.
From chaos-router/:  python -m unittest -v test_control_cli.py"""
import contextlib
import io
import socket
import tempfile
import threading
import time
import unittest
from pathlib import Path

from control import control_cli as cli
from router.control import ControlServer
from router.state import RouterState


@contextlib.contextmanager
def running_server():
	state = RouterState()
	server = ControlServer(("127.0.0.1", 0), state)
	thread = threading.Thread(target=server.serve_forever, daemon=True)
	thread.start()
	try:
		yield server.server_address[1], state
	finally:
		server.shutdown()
		server.server_close()
		thread.join()


class FakeRouter:
	"""Answers every line with an ok ping reply; stop() kills it like a crashed process."""

	def __init__(self, port=0):
		self.listener = socket.socket()
		self.listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
		self.listener.bind(("127.0.0.1", port))
		self.listener.listen(5)
		self.port = self.listener.getsockname()[1]
		self.clients = []
		threading.Thread(target=self._accept, daemon=True).start()

	def _accept(self):
		while True:
			try:
				conn, _ = self.listener.accept()
			except OSError:
				return
			self.clients.append(conn)
			threading.Thread(target=self._serve, args=(conn,), daemon=True).start()

	@staticmethod
	def _serve(conn):
		try:
			stream = conn.makefile("rwb")
			for _line in stream:
				stream.write(b'{"ok": true, "mode": "pass", "pong": 0}\n')
				stream.flush()
		except (OSError, ValueError):
			pass

	def stop(self):
		for sock in [self.listener] + self.clients:
			with contextlib.suppress(OSError):
				sock.shutdown(socket.SHUT_RDWR)
			with contextlib.suppress(OSError):
				sock.close()


class Capture(cli.Console):
	def __init__(self):
		super().__init__(color=False)
		self.lines = []

	def say(self, text=""):
		self.lines.append(text)

	@property
	def text(self):
		return "\n".join(self.lines)


def free_port():
	with socket.socket() as probe:
		probe.bind(("127.0.0.1", 0))
		return probe.getsockname()[1]


class ParseTests(unittest.TestCase):
	def test_commands_become_router_json(self):
		cases = {
			"pass": {"cmd": "pass"}, "loss 20": {"cmd": "loss", "value": 20}, "loss 12.5": {"cmd": "loss", "value": 12.5},
			"delay 100": {"cmd": "delay", "value": 100}, "jitter 30": {"cmd": "jitter", "value": 30},
			"reorder 3": {"cmd": "reorder", "value": 3}, "drop 5": {"cmd": "drop", "value": 5},
			"drop 2s": {"cmd": "drop", "value": "2s"}, "drop #7": {"cmd": "drop", "id": 7},
			"intercept": {"cmd": "intercept"}, "list": {"cmd": "list"}, "show 12": {"cmd": "show", "id": 12},
			"release 4": {"cmd": "release", "id": 4}, "release all": {"cmd": "release", "id": "all"},
			"filter proto=udp port=5000": {"cmd": "filter", "proto": "udp", "port": 5000},
			"filter clear": {"cmd": "filter"},
			"edit 3 hello world": {"cmd": "edit", "id": 3, "payload": "hello world"},
			"edit 3 hex:68690a": {"cmd": "edit", "id": 3, "payload_hex": "68690a"},
			"corrupt rewrite abc xyz": {"cmd": "corrupt", "mode": "rewrite", "old": "abc", "new": "xyz"},
			"bandwidth 500": {"cmd": "bandwidth", "value": 500}, "stats": {"cmd": "stats"}, "STATS": {"cmd": "stats"},
			"reorder 12.5": {"cmd": "reorder", "value": 12.5}, "reorder_gap 4": {"cmd": "reorder_gap", "value": 4},
			"corrupt flip": {"cmd": "corrupt", "mode": "flip"},
			"corrupt flip-bad 25": {"cmd": "corrupt", "mode": "flip-bad", "value": 25},
			"corrupt rewrite cat dog 50": {"cmd": "corrupt", "mode": "rewrite", "old": "cat", "new": "dog", "value": 50},
			"stall 2": {"cmd": "stall", "value": 2}, "stall 1.5s": {"cmd": "stall", "value": 1.5},
			"bandwidth 0": {"cmd": "bandwidth", "value": 0},
		}
		for line, expected in cases.items():
			with self.subTest(line=line):
				self.assertEqual(cli.parse_command(line).request, expected)

	def test_bad_input_is_rejected_before_sending(self):
		for line in ("", "bogus", "loss", "loss abc", "loss 101", "loss nan", "delay -5", "drop", "drop 0", "drop 0s",
		             "release", "release x", "show 0", "filter proto=icmp", "filter port=70000", "edit 3", "edit 3 hex:zz",
		             "corrupt rewrite ab xyz", "reorder 101", "reorder_gap 0", "reorder_gap 1.5",
		             "corrupt", "corrupt melt", "corrupt flip 150", "corrupt flip 10 20", "stall 0", "bandwidth -1", "ping extra", "send", "send x badarg", "json nope"):
			with self.subTest(line=line):
				with self.assertRaises(cli.UsageError):
					cli.parse_command(line)

	def test_send_and_json_reach_commands_the_cli_does_not_know(self):
		self.assertEqual(cli.parse_command("send newfx value=3 mode=flip name=abc").request,
		                 {"cmd": "newfx", "value": 3, "mode": "flip", "name": "abc"})
		self.assertEqual(cli.parse_command('json {"cmd": "x", "n": [1, 2]}').request, {"cmd": "x", "n": [1, 2]})

	def test_adding_a_command_is_one_table_line(self):
		cmd = cli.value_cmd("wobble", "<n>", "test effect", "wobble", positive=True)
		self.assertEqual(cmd.build(["2.5"], "wobble 2.5"), {"cmd": "wobble", "value": 2.5})
		with self.assertRaises(cli.UsageError):
			cmd.build(["0"], "wobble 0")

	def test_quit_needs_confirmation(self):
		self.assertTrue(cli.parse_command("quit").confirm)
		self.assertFalse(cli.parse_command("loss 5").confirm)


class LinkTests(unittest.TestCase):
	def test_refused_message_is_actionable(self):
		link = cli.RouterLink("127.0.0.1", free_port(), 0.5)
		with self.assertRaises(cli.LinkError) as ctx:
			link.request({"cmd": "ping"})
		self.assertIn("refused", str(ctx.exception))
		self.assertIn("--control-host", str(ctx.exception))

	def test_silent_router_times_out_instead_of_hanging(self):
		listener = socket.socket()
		listener.bind(("127.0.0.1", 0))
		listener.listen(1)
		self.addCleanup(listener.close)
		link = cli.RouterLink("127.0.0.1", listener.getsockname()[1], 0.3)
		started = time.monotonic()
		with self.assertRaises(cli.LinkError) as ctx:
			link.request({"cmd": "ping"})
		self.assertLess(time.monotonic() - started, 2)
		self.assertIn("no reply", str(ctx.exception))
		self.assertFalse(link.connected)

	def test_dropped_connection_is_reported_then_reconnects(self):
		with running_server() as (port, _state):
			link = cli.RouterLink("127.0.0.1", port, 1.0)
			self.addCleanup(link.close)
			link.request({"cmd": "ping"})
			link._sock.shutdown(socket.SHUT_RDWR)
			with self.assertRaises(cli.LinkError):
				link.request({"cmd": "ping"})
			self.assertTrue(link.request({"cmd": "ping"})[0]["ok"])


class SessionTests(unittest.TestCase):
	def make(self, port, console, **extra):
		link = cli.RouterLink("127.0.0.1", port, extra.pop("timeout", 1.0))
		self.addCleanup(link.close)
		args = type("Args", (), dict({"raw": False, "yes": True}, **extra))()
		return cli.Session(args, console, link)

	def test_acks_state_changes_and_rejections(self):
		with running_server() as (port, state):
			console = Capture()
			session = self.make(port, console)
			for line in ("loss 20", "delay 150", "jitter 30", "drop 5", "intercept", "release all", "stats"):
				self.assertEqual(session.execute(line), 0, line)
			for line in ("reorder 10", "reorder_gap 3", "corrupt rewrite cat dog 50", "stall 0.2", "bandwidth 64"):
				self.assertEqual(session.execute(line), 0, line)
			settings = state.settings()
			expected = {"loss": 0.2, "delay_ms": 150.0, "jitter_ms": 30.0, "reorder": 0.1, "reorder_gap": 3.0, "corrupt": 0.5, "bandwidth_kbps": 64.0}
			self.assertEqual({key: settings[key] for key in expected}, expected)
			self.assertEqual(state.corruption(), ("rewrite", b"cat", b"dog"))
			self.assertIn("loss 20 -> mode=loss", console.text)
			self.assertIn("counters", console.text)
			self.assertEqual(session.execute("reset"), 0)
			self.assertTrue(state.reset_armed())
			self.assertEqual(session.execute("send brandnew"), 1)  # a command the router does not have
			self.assertIn("REJECTED", console.text)
			self.assertIn("does not implement 'brandnew'", console.text)
			self.assertEqual(session.execute("show 99"), 1)
			before = state.stats()["seen"]
			self.assertEqual(session.execute("loss banana"), 1)  # typo never reaches the router
			self.assertEqual(state.stats()["seen"], before)
			self.assertEqual(session.execute("pass"), 0)
			self.assertEqual(state.settings()["loss"], 0.0)

	def test_send_passthrough_gets_the_routers_own_answer(self):
		with running_server() as (port, state):
			console = Capture()
			session = self.make(port, console)
			self.assertEqual(session.execute("send loss value=40"), 0)
			self.assertEqual(state.settings()["loss"], 0.4)
			self.assertEqual(session.execute("send brandnew value=1"), 1)
			self.assertIn("does not implement 'brandnew'", console.text)

	def test_link_error_gives_exit_code_2(self):
		console = Capture()
		session = self.make(free_port(), console, timeout=0.3)
		self.assertEqual(session.execute("loss 5"), 2)
		self.assertIn("LINK ERROR", console.text)

	def test_quit_refused_without_confirmation(self):
		with running_server() as (port, _state):
			console = Capture()
			session = self.make(port, console, yes=False)
			self.assertEqual(session.execute("quit"), 0)
			self.assertIn("refusing to stop the router", console.text)

	def test_script_runs_in_order_and_stops_on_failure_or_dead_link(self):
		with running_server() as (port, state):
			with tempfile.TemporaryDirectory() as directory:
				script = Path(directory) / "demo.txt"
				script.write_text("# c\necho step\nloss 10\nbogus\ndelay 50\n")
				session = self.make(port, Capture())
				self.assertEqual(session.run_script(str(script)), 1)
				self.assertEqual(state.settings()["delay_ms"], 0)
				self.assertEqual(session.run_script(str(script), keep_going=True), 1)
				self.assertEqual(state.settings()["delay_ms"], 50)
		dead = self.make(free_port(), Capture(), timeout=0.3)
		with tempfile.TemporaryDirectory() as directory:
			script = Path(directory) / "d.txt"
			script.write_text("loss 1\nloss 2\nloss 3\n")
			console = dead.console
			self.assertEqual(dead.run_script(str(script), keep_going=True), 2)
			self.assertEqual(console.text.count("LINK ERROR"), 1)

	def test_main_one_shot_exit_status(self):
		with running_server() as (port, state):
			base = ["--host", "127.0.0.1", "--port", str(port), "--no-color"]
			with contextlib.redirect_stdout(io.StringIO()) as out:
				self.assertEqual(cli.main(base + ["loss", "25"]), 0)
				self.assertEqual(cli.main(base + ["reorder", "2"]), 0)
				self.assertEqual(cli.main(base + ["reset"]), 0)
				self.assertEqual(cli.main(base + ["send", "brandnew"]), 1)  # a command the router does not have
			self.assertIn("ACK", out.getvalue())
			self.assertEqual(state.settings()["loss"], 0.25)
		with contextlib.redirect_stdout(io.StringIO()):
			self.assertEqual(cli.main(["--host", "127.0.0.1", "--port", str(free_port()), "--timeout", "0.3", "ping"]), 2)

	def test_demo_script_only_uses_parseable_commands(self):
		script = Path(cli.__file__).with_name("demo_script.txt")
		local = ("echo", "sleep", "pause")
		for raw in script.read_text().splitlines():
			line = raw.strip()
			if line and not line.startswith("#") and line.split()[0] not in local:
				with self.subTest(line=line):
					cli.parse_command(line)


class MonitorTests(unittest.TestCase):
	def wait_for(self, predicate, timeout=5.0):
		end = time.monotonic() + timeout
		while time.monotonic() < end:
			if predicate():
				return True
			time.sleep(0.02)
		return False

	def test_health_check_flags_outage_once_and_recovery(self):
		console, recovered = Capture(), []
		router = FakeRouter()
		port = router.port
		monitor = cli.Monitor(cli.RouterLink("127.0.0.1", port, 0.3), console, 0.05, 0, 2, on_recover=lambda: recovered.append(1))
		monitor.start()
		self.addCleanup(monitor.stop)
		self.assertTrue(self.wait_for(lambda: monitor.healthy is True))
		router.stop()
		self.assertTrue(self.wait_for(lambda: monitor.healthy is False), console.text)
		time.sleep(0.3)
		self.assertEqual(console.text.count("ROUTER NOT RESPONDING"), 1)
		router = FakeRouter(port)
		self.addCleanup(router.stop)
		self.assertTrue(self.wait_for(lambda: monitor.healthy is True), console.text)
		self.assertIn("back UP", console.text)
		self.assertTrue(recovered)

	def test_live_stats_line_with_rate(self):
		console = Capture()
		with running_server() as (port, state):
			monitor = cli.Monitor(cli.RouterLink("127.0.0.1", port, 1.0), console, 0, 0.05)
			monitor.start()
			try:
				self.assertTrue(self.wait_for(lambda: "[stats]" in console.text))
				state.record("seen")
				self.assertTrue(self.wait_for(lambda: "pkt/s" in console.text))
			finally:
				monitor.stop()
		self.assertIn("loss 0%", console.text)


class RunStatsTests(unittest.TestCase):
	"""`results` reads the vm1 and vm2 logs of the run."""

	def write_logs(self, folder: str) -> None:
		import json
		client = [
			{"event": "sent", "run": "udp-1", "proto": "udp", "seq": 0, "sent_at": 100.0},
			{"event": "sent", "run": "udp-1", "proto": "udp", "seq": 1, "sent_at": 100.2},
			{"event": "sent", "run": "udp-1", "proto": "udp", "seq": 2, "sent_at": 100.4},
			{"event": "sent", "run": "udp-1", "proto": "udp", "seq": 3, "sent_at": 100.6},
			{"event": "report", "run": "udp-1", "proto": "udp", "seq": 0, "verdict": "GOOD"},
			{"event": "report", "run": "udp-1", "proto": "udp", "seq": 1, "verdict": "BAD"},
			{"event": "no_report", "run": "udp-1", "proto": "udp", "seq": 2},
			{"event": "report", "run": "udp-1", "proto": "udp", "seq": 2, "verdict": "GOOD"},  # late: first verdict stands
			{"event": "sent", "run": "tcp-1", "proto": "tcp", "seq": 0, "sent_at": 100.0},
			{"event": "send_error", "run": "tcp-1", "proto": "tcp", "error": "Connection reset by peer"},
		]
		server = [
			{"event": "recv", "run": "udp-1", "seq": 0, "verdict": "GOOD", "sent_at": 100.0, "recv_at": 100.010},
			{"event": "recv", "run": "udp-1", "seq": 3, "verdict": "GOOD", "sent_at": 100.6, "recv_at": 100.630},
			{"event": "recv", "run": "udp-1", "seq": 1, "verdict": "BAD", "sent_at": 100.2, "recv_at": 105.0},
		]
		for name, rows in (("client.jsonl", client), ("server.jsonl", server)):
			with open(Path(folder) / name, "w") as f:
				f.write("".join(json.dumps(r) + "\n" for r in rows) + '{"partial')

	def test_counts_delay_and_jitter_per_run(self) -> None:
		with tempfile.TemporaryDirectory() as folder:
			self.write_logs(folder)
			rows = {r["run"]: r for r in cli.run_stats(folder)}
		udp, tcp = rows["udp-1"], rows["tcp-1"]
		self.assertEqual((udp["sent"], udp["good"], udp["bad"], udp["no_report"], udp["waiting"]), (4, 1, 1, 1, 1))
		self.assertAlmostEqual(udp["delay_ms"], 20.0, places=3)   # intact only: 10 and 30 ms
		self.assertAlmostEqual(udp["jitter_ms"], 20.0, places=3)
		self.assertEqual((tcp["sent"], tcp["waiting"], tcp["error"]), (1, 1, "Connection reset by peer"))
		self.assertIsNone(tcp["delay_ms"])

	def test_router_drops_and_tcp_resends(self) -> None:
		# drop 5 on TCP: three originals and two re-sends dropped, then one merged re-send gets through.
		import json
		with tempfile.TemporaryDirectory() as folder:
			self.write_logs(folder)
			seg = lambda action, seq, n: {"run": "tcp-1", "proto": "tcp", "action": action, "sport": 4000,
				"tcp_seq": 1000 + seq, "payload_len": n}
			router = [seg("passed", 0, 200), seg("dropped", 200, 200), seg("dropped", 400, 200),
				seg("dropped", 400, 200), seg("dropped", 600, 200), seg("dropped", 200, 600),
				seg("passed", 200, 600), seg("passed", 800, 200),
				{"run": "udp-1", "proto": "udp", "action": "dropped"}]
			(Path(folder) / "router.jsonl").write_text("".join(json.dumps(r) + "\n" for r in router))
			rows = {r["run"]: r for r in cli.run_stats(folder)}
			text = "\n".join(cli.stats_lines(folder))
		self.assertEqual((rows["tcp-1"]["router_dropped"], rows["tcp-1"]["resent"]), (5, 3))
		self.assertEqual((rows["udp-1"]["router_dropped"], rows["udp-1"]["resent"]), (1, None))
		self.assertAlmostEqual(rows["udp-1"]["max_delay_ms"], 30.0, places=3)
		self.assertIn("TCP sent the missing data again", text)

	def test_results_and_logs_commands(self) -> None:
		with tempfile.TemporaryDirectory() as folder:
			self.write_logs(folder)
			router = FakeRouter()
			try:
				console = Capture()
				args = cli.parse_args(["--host", "127.0.0.1", "--port", str(router.port), "--logs", folder])
				session = cli.Session(args, console, cli.RouterLink("127.0.0.1", router.port))
				self.assertEqual(session.execute("logs"), 0)
				self.assertEqual(session.execute("results"), 0)
				text = console.text
			finally:
				router.stop()
		self.assertIn("client.jsonl", text)
		self.assertIn("analysis/compare.py", text)
		self.assertIn("udp-1", text)
		self.assertIn("Connection reset by peer", text)
		self.assertIn("ACK  stats", text)

	def test_results_without_logs_explains(self) -> None:
		console = Capture()
		session = cli.Session(cli.parse_args(["--host", "127.0.0.1"]), console, cli.RouterLink("127.0.0.1", 1))
		self.assertEqual(session.execute("results"), 1)
		self.assertIn("--logs", console.text)


if __name__ == "__main__":
	unittest.main()
