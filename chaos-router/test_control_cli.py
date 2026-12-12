"""Tests for control/control_cli.py against the real router ControlServer.
Run from chaos-router/:  python -m unittest -v test_control_cli.py"""
import contextlib
import io
import threading
import unittest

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


class ParseTests(unittest.TestCase):
	def test_commands_become_router_json(self):
		cases = {
			"pass": {"cmd": "pass"}, "loss 20": {"cmd": "loss", "value": 20},
			"delay 100": {"cmd": "delay", "value": 100}, "jitter 30": {"cmd": "jitter", "value": 30},
			"reorder 3": {"cmd": "reorder", "value": 3}, "drop 5": {"cmd": "drop", "value": 5},
			"drop 2s": {"cmd": "drop", "value": "2s"}, "drop #7": {"cmd": "drop", "id": 7},
			"intercept": {"cmd": "intercept"}, "release 4": {"cmd": "release", "id": 4},
			"release all": {"cmd": "release", "id": "all"}, "stats": {"cmd": "stats"},
		}
		for line, expected in cases.items():
			with self.subTest(line=line):
				self.assertEqual(cli.parse_command(line), expected)

	def test_bad_input_is_rejected_before_sending(self):
		for line in ("", "bogus", "loss", "loss abc", "loss 101", "delay -5", "drop 0", "reorder 1.5", "release x"):
			with self.subTest(line=line):
				with self.assertRaises(cli.UsageError):
					cli.parse_command(line)


class LiveTests(unittest.TestCase):
	def test_acknowledgments_and_state_change(self):
		with running_server() as (port, state):
			link = cli.RouterLink("127.0.0.1", port, 1.0)
			self.addCleanup(link.close)
			out = io.StringIO()
			with contextlib.redirect_stdout(out):
				self.assertEqual(cli.run_line(link, "loss 20"), 0)
				self.assertEqual(cli.run_line(link, "delay 150"), 0)
				self.assertEqual(cli.run_line(link, "jitter 30"), 0)
				self.assertEqual(cli.run_line(link, "drop 5"), 0)
				self.assertEqual(cli.run_line(link, "intercept"), 0)
				self.assertEqual(cli.run_line(link, "release all"), 0)
				self.assertEqual(cli.run_line(link, "stats"), 0)
				self.assertEqual(cli.run_line(link, "reorder 2"), 1)  # router build has no reorder yet
			self.assertEqual(state.settings(), {"loss": 0.2, "delay_ms": 150.0, "jitter_ms": 30.0})
			text = out.getvalue()
			self.assertIn("ACK  loss 20", text)
			self.assertIn("counters", text)
			self.assertIn("REJECTED  reorder 2 -> router says: unknown command", text)
			with contextlib.redirect_stdout(io.StringIO()):
				cli.run_line(link, "pass")
			self.assertEqual(state.settings()["loss"], 0.0)

	def test_unreachable_router_gives_error_not_crash(self):
		link = cli.RouterLink("127.0.0.1", 1, 0.3)
		with contextlib.redirect_stdout(io.StringIO()) as out:
			self.assertEqual(cli.run_line(link, "loss 5"), 2)
		self.assertIn("cannot reach router", out.getvalue())


if __name__ == "__main__":
	unittest.main()
