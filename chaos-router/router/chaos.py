from __future__ import annotations

import argparse
import heapq
import itertools
import json
import select
import signal
import sys
import threading
import time
from collections.abc import Iterable
from typing import Any

from .control import ControlServer
from .corrupt import apply_corruption, plan_corruption
from .log import RouterLog
from .packet import TCPResizeTracker, packet_details
from .reorder import ReorderBuffer, release
from .reset import RawInjector, build_resets, send_resets
from .state import RouterState


class PacketScheduler:
	"""Holds delayed packets and releases (accepts) each one when its delay expires.

	A single background thread sleeps on a min-heap keyed by release time, so
	delays don't block the main NFQUEUE loop.
	"""

	def __init__(self, state: RouterState, router_log: RouterLog) -> None:
		self._state = state
		self._log = router_log
		# Guards _pending/_closing and lets the worker sleep until woken or timed out.
		self._condition = threading.Condition()
		# Heap entries: (release_at, sequence, packet, delay_seconds, seen).
		# release_at uses time.monotonic(), so wall-clock changes don't affect it.
		self._pending: list[tuple[float, int, Any, float, int]] = []
		# Monotonic tie-breaker: when release times are equal, the heap never
		# falls through to comparing packet objects, and order stays FIFO.
		self._sequence = itertools.count()
		self._closing = False
		self._thread = threading.Thread(target=self._run, name="packet-timer")
		self._thread.start()

	def schedule(self, packet: Any, delay_seconds: float, seen: int) -> None:
		"""Queue a packet to be accepted after delay_seconds."""
		# Keep the packet valid after the NFQUEUE callback returns.
		packet.retain()
		release_at = time.monotonic() + delay_seconds
		with self._condition:
			if self._closing:
				raise RuntimeError("cannot schedule a packet while shutting down")
			heapq.heappush(self._pending, (release_at, next(self._sequence), packet, delay_seconds, seen))
			# Wake the worker: the new packet may be due sooner than what it's waiting on.
			self._condition.notify()

	def close(self) -> None:
		"""Stop accepting new packets, flush everything pending immediately, and join the worker."""
		with self._condition:
			self._closing = True
			# Rewrite every release time to "now" so remaining packets are
			# released right away instead of waiting out their delays.
			# Sequence numbers are kept, so original order is preserved.
			now = time.monotonic()
			self._pending = [(now, sequence, packet, delay, seen) for _, sequence, packet, delay, seen in self._pending]
			heapq.heapify(self._pending)
			self._condition.notify_all()
		self._thread.join()

	def _run(self) -> None:
		"""Worker loop: sleep until the earliest packet is due, then accept it."""
		while True:
			with self._condition:
				# Idle until there is work or we're told to shut down.
				while not self._pending and not self._closing:
					self._condition.wait()
				# Shutting down with nothing left to flush: exit the thread.
				if self._closing and not self._pending:
					return

				# Peek at the earliest-due packet without removing it.
				release_at, _, packet, delay_seconds, seen = self._pending[0]
				remaining = release_at - time.monotonic()
				if remaining > 0:
					# Not due yet. Sleep until due, or until woken early by a
					# new (possibly sooner) packet or by close(); then re-check.
					# min() caps the wait at the platform's maximum timeout.
					self._condition.wait(min(remaining, threading.TIMEOUT_MAX))
					continue
				heapq.heappop(self._pending)

			# Lock released before doing I/O so schedule() isn't blocked.
			self._log.write(packet, "passed", delay_seconds * 1000, seen)
			packet.accept()
			self._state.record("passed")


def _plan_corruption(state: RouterState, packet: Any) -> tuple[str, bytes] | None:
	"""Return (mode, corrupted payload) when this packet will be corrupted, else None."""
	if not state.should_corrupt():
		return None
	mode, old, new = state.corruption()
	try:
		corrupted = plan_corruption(packet, mode, int(state.settings()["corrupt_bits"]), old, new)
	except (ValueError, RuntimeError):
		# Unparseable packet, or Scapy missing: forward it unchanged.
		return None
	return None if corrupted is None else (mode, corrupted)


def _apply_corruption(state: RouterState, packet: Any, corruption: tuple[str, bytes] | None) -> None:
	"""Write a planned corruption into the packet and count it."""
	if corruption is None:
		return
	try:
		apply_corruption(packet, *corruption)
	except (ValueError, RuntimeError):
		# The packet cannot be rewritten (e.g. a fragmented UDP datagram): forward it unchanged.
		return
	state.record("corrupted")


def make_callback(state: RouterState, scheduler: PacketScheduler, router_log: RouterLog, tcp_tracker: TCPResizeTracker | None = None, reorder_buffer: ReorderBuffer | None = None, stall_buffer: ReorderBuffer | None = None, inject: Any = None):
	"""Build the per-packet NFQUEUE callback, closed over shared state, scheduler, and log.

	reorder_buffer and stall_buffer are optional: without one, that effect is off.
	inject(destination, packet_bytes) sends a TCP RST for the reset effect;
	without it, a raw socket is opened on the first reset.
	The stall buffer is a second ReorderBuffer used only for its deadlines:
	every stalled packet shares the stall's end time, so they are released
	together, in arrival order, by ReorderBuffer.expired().
	"""
	if inject is None:
		inject = RawInjector().send

	def handle(packet: Any) -> None:
		# "seen" returns this packet's sequence number among all packets seen.
		seen = state.record("seen")
		filter_active = bool(state.filter_settings())
		matches = True
		if state.intercept_enabled() or filter_active:
			details = packet_details(packet)
			matches = state.packet_matches_filter(details.get("protocol"), details.get("src_port"), details.get("dst_port"))
		if matches and state.intercept_enabled():
			packet_id = state.hold(packet, seen)
			if packet_id is not None:
				router_log.write(packet, "intercepted", seen=seen)
				return
			packet.accept()
			state.record("passed")
			router_log.write(packet, "passed", seen=seen)
			return
		if tcp_tracker is not None:
			try:
				tcp_tracker.rewrite_packet(packet)
			except ValueError:
				packet.drop()
				state.record("dropped")
				router_log.write(packet, "dropped", seen=seen)
				return
		# Armed reset: the next matching TCP packet is dropped and both ends get
		# an RST built from its sequence numbers. Other packets pass it by.
		if matches and state.reset_armed():
			resets = build_resets(bytes(packet.get_payload()))
			if resets is not None and state.consume_reset():
				router_log.write(packet, "reset", seen=seen, extra={"rst_sent": len(resets)})
				packet.drop()
				state.record("reset")
				send_resets(resets, inject)
				return
		if matches and state.consume_drop():
			packet.drop()
			state.record("dropped")
			router_log.write(packet, "dropped", seen=seen)
			return
		# During a stall, every matching packet is held and no other effect applies.
		stall_deadline = state.stall_deadline() if matches and stall_buffer is not None else None
		if stall_deadline is not None:
			# gap is unused here: stalled packets are released only by their deadline.
			if stall_buffer.hold(packet, seen, gap=1, timeout_seconds=max(0.0, stall_deadline - time.monotonic())):
				state.record("stalled")
				router_log.write(packet, "stalled", seen=seen)
				return
		# decide() returns None => drop, a positive float => delay (seconds), 0 => pass.
		delay_seconds = state.decide() if matches else 0
		if delay_seconds is None:
			# Log before the verdict: the payload (and its run/seq) may be gone after it.
			router_log.write(packet, "dropped", seen=seen)
			packet.drop()
			state.record("dropped")
			return
		# Corruption is planned now but applied only after this packet's log
		# line is written: the log reads each message's run/seq from the
		# payload, and a flipped bit could make them unreadable.
		corruption = _plan_corruption(state, packet) if matches else None
		extra = {"corrupt": corruption[0]} if corruption else None
		if matches and reorder_buffer is not None and state.should_reorder():
			settings = state.settings()
			# hold() returns False when the buffer is full; the packet then continues normally.
			if reorder_buffer.hold(packet, seen, int(settings["reorder_gap"]), settings["reorder_timeout_ms"] / 1000):
				state.record("reordered")
				router_log.write(packet, "reordered", seen=seen, extra=extra)
				_apply_corruption(state, packet, corruption)
				return
		# Bandwidth cap: reserve time on the simulated link. The wait is added on
		# top of any delay, and a full queue drops the packet like a real router.
		if matches:
			size = packet.get_payload_len() if hasattr(packet, "get_payload_len") else len(packet.get_payload())
			wait = state.bandwidth_wait(size)
			if wait is None:
				router_log.write(packet, "dropped", seen=seen, extra={"reason": "bandwidth"})
				packet.drop()
				state.record("dropped")
				return
			if wait > 0:
				state.record("throttled")
				delay_seconds += wait
				extra = {**(extra or {}), "bandwidth_ms": round(wait * 1000, 3)}
		if delay_seconds > 0:
			# Verdict is deferred: the scheduler accepts the packet later.
			state.record("delayed")
			router_log.write(packet, "delayed", delay_seconds * 1000, seen, extra=extra)
			_apply_corruption(state, packet, corruption)
			scheduler.schedule(packet, delay_seconds, seen)
		else:
			router_log.write(packet, "passed", seen=seen, extra=extra)
			_apply_corruption(state, packet, corruption)
			packet.accept()
			state.record("passed")
		# This packet went past any held-back ones, so count them down and
		# release those that are due. Released after this packet's verdict,
		# so they really do arrive after it.
		if matches and reorder_buffer is not None:
			release(reorder_buffer.packet_passed(), state, router_log)

	return handle


def print_stats(state: RouterState) -> None:
	"""Print current counters as one line of sorted-key JSON (also used on SIGUSR1 and exit)."""
	print(json.dumps(state.stats(), sort_keys=True), flush=True)


def run(queue_num: int = 0, queue_maxlen: int = 4096, log_path: str | None = None, control_host: str = "127.0.0.1", control_port: int = 9003, checksum_mode: str = "fix", resize_enabled: bool = False, max_held_packets: int = 256) -> None:
	"""Run the router until SIGINT/SIGTERM: bind the queue, start the control server, process packets."""
	# Imported lazily so the module can load (e.g. for tests/--help) without the binding installed.
	try:
		from netfilterqueue import NetfilterQueue
	except ImportError as exc:
		raise RuntimeError("NetfilterQueue is not installed in this Python environment. Install the Python binding and libnetfilter_queue on the router.") from exc

	state = RouterState(max_held_packets)
	try:
		import scapy.layers.inet  # noqa: F401
		tcp_tracker: TCPResizeTracker | None = TCPResizeTracker()
	except ImportError as exc:
		if resize_enabled:
			raise RuntimeError("--resize requires Scapy; install requirements.txt") from exc
		tcp_tracker = None
	router_log = RouterLog(log_path)
	queue = NetfilterQueue()
	scheduler = PacketScheduler(state, router_log)
	reorder_buffer = ReorderBuffer(max_held_packets)
	stall_buffer = ReorderBuffer(max_held_packets)
	# Set by the signal handler to tell the main loop to exit.
	stopping = threading.Event()
	control_server: ControlServer | None = None
	control_thread: threading.Thread | None = None
	# Tracks whether bind() succeeded, so cleanup only unbinds a bound queue.
	bound = False

	def stop(_signum: int, _frame: Any) -> None:
		# Idempotent: repeated Ctrl+C / SIGTERM won't re-print or re-trigger.
		if stopping.is_set():
			return
		stopping.set()
		print("\nStopping NFQUEUE router...", flush=True)

	signal.signal(signal.SIGINT, stop)
	signal.signal(signal.SIGTERM, stop)
	# SIGUSR1 dumps stats on demand without stopping the router.
	signal.signal(signal.SIGUSR1, lambda _signum, _frame: print_stats(state))

	try:
		queue.bind(queue_num, make_callback(state, scheduler, router_log, tcp_tracker, reorder_buffer, stall_buffer), max_len=queue_maxlen)
		bound = True
		# Control server runs in a daemon thread so it can't block process exit.
		control_server = ControlServer((control_host, control_port), state, router_log, stopping, checksum_mode, tcp_tracker, resize_enabled, reorder_buffer, stall_buffer)
		control_thread = threading.Thread(target=control_server.serve_forever, name="control-server", daemon=True)
		control_thread.start()

		# Startup banner; reports the actual bound port (useful if control_port was 0).
		print(json.dumps({"status": "running", "queue": queue_num, "maxlen": queue_maxlen, "control": f"{control_host}:{control_server.server_address[1]}", "log": log_path}), flush=True)

		# Sleep until the kernel has a packet for us, then handle every packet
		# waiting (run(block=False) drains the queue). Polling on a timer instead
		# made each packet wait for the next tick, adding up to 10 ms of delay.
		# The 10 ms select timeout bounds how late a reorder/stall timeout or a
		# stop request can be noticed while no packets are arriving.
		queue_fd = queue.get_fd()
		while not stopping.is_set():
			ready, _, _ = select.select([queue_fd], [], [], 0.01)
			if ready:
				queue.run(block=False)
			# Release held-back packets whose timeout passed (e.g. traffic stopped).
			release(reorder_buffer.expired(), state, router_log)
			# Release stalled packets once the stall has ended.
			release(stall_buffer.expired(), state, router_log)
	finally:
		# Cleanup order: stop control, flush delayed and intercepted packets,
		# unbind the queue, then print final stats.
		if control_server is not None and control_thread is not None:
			control_server.shutdown()
			control_server.server_close()
			control_thread.join()
		scheduler.close()
		release(reorder_buffer.take_all(), state, router_log)
		release(stall_buffer.take_all(), state, router_log)
		for _packet_id, held in state.take_all_held():
			try:
				if tcp_tracker is not None:
					tcp_tracker.rewrite_packet(held.packet)
			except (ValueError, RuntimeError):
				held.packet.drop()
				state.record("dropped")
				router_log.write(held.packet, "dropped", seen=held.seen)
			else:
				held.packet.accept()
				state.record("passed")
				router_log.write(held.packet, "passed", seen=held.seen)
		if bound:
			queue.unbind()
		print_stats(state)


def parse_args(argv: Iterable[str] | None = None) -> argparse.Namespace:
	parser = argparse.ArgumentParser(description="NFQUEUE Chaos Router")
	parser.add_argument("--queue-num", type=int, default=0)
	parser.add_argument("--queue-maxlen", type=int, default=4096)
	parser.add_argument("--log", default="/tmp/chaos-router.jsonl")
	parser.add_argument("--control-host", default="127.0.0.1", help="Control bind address (use a trusted management IP for remote control)")
	parser.add_argument("--control-port", type=int, default=9003)
	parser.add_argument("--max-held-packets", type=int, default=256)
	parser.add_argument("--checksum", choices=("fix", "break"), default="fix", help="Recompute or preserve the UDP checksum after editing")
	parser.add_argument("--resize", action="store_true", help="Request length-changing TCP edits (currently unsupported)")
	return parser.parse_args(argv)


def main(argv: Iterable[str] | None = None) -> int:
	"""CLI entry point. Returns a process exit code (0 ok, 1 on runtime/setup error)."""
	args = parse_args(argv)
	try:
		run(args.queue_num, args.queue_maxlen, args.log, args.control_host, args.control_port, args.checksum, args.resize, args.max_held_packets)
	except RuntimeError as exc:
		print(f"error: {exc}", file=sys.stderr)
		return 1
	return 0


if __name__ == "__main__":
	raise SystemExit(main())