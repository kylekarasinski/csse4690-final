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


# ---- copies whose seq was damaged, identified by send time ----

RUN = "udp-120000-abcd"
SENT_AT = {0: 1797210000.1234567, 1: 1797210000.3234567}


def client_log(verdicts):
	rows = [{"run": RUN, "proto": "udp", "label": "corrupt=50", "event": "start", "at": SENT_AT[0]}]
	for seq, verdict in verdicts.items():
		rows.append({"run": RUN, "proto": "udp", "label": "corrupt=50", "event": "sent", "seq": seq, "sent_at": SENT_AT[seq]})
		if verdict == "NO REPORT":
			rows.append({"run": RUN, "proto": "udp", "label": "corrupt=50", "event": "no_report", "seq": seq})
		else:
			rows.append({"run": RUN, "proto": "udp", "label": "corrupt=50", "event": "report", "seq": seq, "verdict": verdict})
	return rows


def router_log(corrupt_seq=None):
	rows = []
	for seq in SENT_AT:
		row = {"run": RUN, "proto": "udp", "action": "passed", "seqs": [seq], "time": "2026-12-13T12:00:00+00:00"}
		if seq == corrupt_seq:
			row["corrupt"] = "flip"
		rows.append(row)
	return rows


def good_copy(seq):
	return {"event": "recv", "proto": "udp", "run": RUN, "seq": seq, "sent_at": SENT_AT[seq],
	        "recv_at": SENT_AT[seq] + 0.002, "hash_ok": True, "verdict": "GOOD"}


def analyse_all(client, server, router):
	with contextlib.redirect_stdout(io.StringIO()):
		return compare.analyse(client, server, router)


class DamagedSeqTests(unittest.TestCase):
	def test_copy_with_damaged_seq_key_is_identified_by_send_time(self):
		# The flip turned "seq" into "sdq": the server logged no seq, and its BAD
		# report could not name the message, so the client timed out.
		raw = '{"run":"%s","proto":"udp","sdq":1,"sent_at":%r,"body":"msg 1"' % (RUN, SENT_AT[1])
		damaged = {"event": "recv", "proto": "udp", "run": RUN, "seq": None, "recv_at": SENT_AT[1] + 0.002,
		           "hash_ok": False, "verdict": "BAD", "reason": "hash mismatch", "raw": raw}
		summaries, messages, mismatches = analyse_all(client_log({0: "GOOD", 1: "NO REPORT"}), [good_copy(0), damaged], router_log(corrupt_seq=1))
		self.assertEqual(mismatches, [])
		row = next(m for m in messages if m["seq"] == 1)
		self.assertEqual((row["copies_received"], row["bad_copies"]), (1, 1))
		self.assertEqual(summaries[0]["bad_copies"], 1)

	def test_copy_with_wrong_seq_number_counts_for_its_real_message(self):
		# The flip turned seq 1 into seq 0: the send time still names seq 1.
		raw = '{"run":"%s","proto":"udp","seq":0,"sent_at":%r,"body":"msg 1"' % (RUN, SENT_AT[1])
		damaged = {"event": "recv", "proto": "udp", "run": RUN, "seq": 0, "recv_at": SENT_AT[1] + 0.002,
		           "hash_ok": False, "verdict": "BAD", "reason": "hash mismatch", "raw": raw}
		_, messages, mismatches = analyse_all(client_log({0: "GOOD", 1: "NO REPORT"}), [good_copy(0), damaged], router_log(corrupt_seq=1))
		self.assertEqual(mismatches, [])
		by_seq = {m["seq"]: m for m in messages}
		self.assertEqual(by_seq[0]["bad_copies"], 0)
		self.assertEqual(by_seq[1]["bad_copies"], 1)

	def test_forwarded_packet_that_never_arrives_is_still_flagged(self):
		_, _, mismatches = analyse_all(client_log({0: "GOOD", 1: "NO REPORT"}), [good_copy(0)], router_log(corrupt_seq=1))
		self.assertEqual([(m["seq"], m["problem"]) for m in mismatches], [(1, "router forwarded it but server never received it")])


if __name__ == "__main__":
	unittest.main()
