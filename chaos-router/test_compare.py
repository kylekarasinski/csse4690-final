"""Tests for analysis/compare.py log joining.
Run from chaos-router/:  python -m unittest -v test_compare.py"""
import contextlib
import importlib.util
import io
import unittest
from pathlib import Path

_spec = importlib.util.spec_from_file_location("compare", Path(__file__).parent / "analysis" / "compare.py")
compare = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(compare)


def client_run(run, proto, start, seqs, verdicts):
	"""Client log rows for one run: start, one send per seq, then each verdict."""
	rows = [{"event": "start", "run": run, "proto": proto, "label": "corrupt=20", "at": start}]
	for i, seq in enumerate(seqs):
		rows.append({"event": "sent", "run": run, "proto": proto, "seq": seq, "sent_at": start + i * 0.05})
	for seq, verdict in verdicts.items():
		event = "no_report" if verdict == "NO REPORT" else "report"
		rows.append({"event": event, "run": run, "proto": proto, "seq": seq, "verdict": verdict})
	return rows


def recv(run, proto, seq, at, ok=True):
	return {"event": "recv", "run": run, "proto": proto, "seq": seq, "recv_at": at, "hash_ok": ok}


def analyse(client, server):
	with contextlib.redirect_stdout(io.StringIO()):
		return compare.analyse(client, server, [])


class GarbledRunIdTests(unittest.TestCase):
	def setUp(self):
		# Two runs back to back, the way run_experiments.sh does them.
		self.client = (client_run("udp-a", "udp", 100.0, [0, 1, 2], {0: "GOOD", 1: "BAD", 2: "GOOD"})
		               + client_run("tcp-b", "tcp", 200.0, [0, 1], {0: "GOOD", 1: "NO REPORT"}))

	def test_copy_with_missing_run_counts_for_the_run_in_progress(self):
		server = [recv("udp-a", "udp", 0, 100.01), recv(None, "udp", 1, 100.06, ok=False),
		          recv("udp-a", "udp", 2, 100.11), recv("tcp-b", "tcp", 0, 200.01)]
		summaries, messages, mismatches = analyse(self.client, server)
		row = next(m for m in messages if m["run"] == "udp-a" and m["seq"] == 1)
		self.assertEqual((row["copies_received"], row["bad_copies"]), (1, 1))
		self.assertEqual(next(s for s in summaries if s["run"] == "udp-a")["bad_copies"], 1)
		self.assertEqual([m for m in mismatches if m["run"] == "udp-a"], [])

	def test_garbled_run_explains_no_report(self):
		# The server's report for this copy carried the garbled id, so the client never matched it.
		server = [recv("udp-a", "udp", 0, 100.01), recv("udp-a", "udp", 1, 100.06, ok=False),
		          recv("udp-a", "udp", 2, 100.11), recv("tcp-b", "tcp", 0, 200.01),
		          recv("tcp-bXgarbled", "tcp", 1, 200.06, ok=False)]
		_, messages, mismatches = analyse(self.client, server)
		row = next(m for m in messages if m["run"] == "tcp-b" and m["seq"] == 1)
		self.assertEqual(row["bad_copies"], 1)
		self.assertEqual(mismatches, [])

	def test_late_report_with_intact_run_is_still_flagged(self):
		server = [recv("udp-a", "udp", 0, 100.01), recv("udp-a", "udp", 1, 100.06, ok=False),
		          recv("udp-a", "udp", 2, 100.11), recv("tcp-b", "tcp", 0, 200.01), recv("tcp-b", "tcp", 1, 200.06)]
		_, _, mismatches = analyse(self.client, server)
		self.assertEqual([(m["run"], m["seq"]) for m in mismatches], [("tcp-b", 1)])
		self.assertIn("late report", mismatches[0]["problem"])

	def test_copy_outside_every_run_is_ignored(self):
		server = [recv(None, "udp", 1, 500.0, ok=False), recv(None, "tcp", 1, 100.05, ok=False)]
		_, messages, _ = analyse(self.client, server)
		self.assertEqual(sum(m["copies_received"] for m in messages), 0)


if __name__ == "__main__":
	unittest.main()
