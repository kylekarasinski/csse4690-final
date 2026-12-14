from __future__ import annotations

import json
import socketserver
import time
import threading
from typing import Any

from .effects import DEFAULTS
from .log import RouterLog
from .packet import TCPResizeTracker, edit_udp_payload, packet_details
from .reorder import ReorderBuffer, release
from .state import RouterState

# Maps the short command name to the RouterState setting it controls.
_DIRECT_SETTINGS = {"loss": "loss", "delay": "delay_ms", "jitter": "jitter_ms", "reorder": "reorder", "reorder_gap": "reorder_gap", "bandwidth": "bandwidth_kbps"}
# Commands sent as a percentage (e.g. 20) and stored as a fraction (0.2).
_PERCENT_COMMANDS = frozenset({"loss", "reorder"})


class ControlRequestHandler(socketserver.StreamRequestHandler):
	"""Handles one client connection speaking newline-delimited JSON.

	Each line is a command object ({"cmd": ...}); each gets exactly one JSON
	line in reply. The connection stays open for multiple commands.
	"""

	server: ControlServer

	def handle(self) -> None:
		# Read up to 64 KiB + 1 byte per line; the extra byte lets us detect
		# oversize lines without buffering unbounded input. Loop ends on EOF.
		while line := self.rfile.readline(65537):
			if len(line) > 65536:
				# Can't resync mid-line, so report the error and drop the connection.
				self._reply({"ok": False, "error": "command line too long"})
				return
			try:
				request = json.loads(line)
				reply = self._dispatch(request)
			# Bad input (malformed JSON, bad encoding, invalid values raised by
			# _dispatch or state) becomes an error reply; the connection stays open.
			except (json.JSONDecodeError, UnicodeDecodeError, TypeError, ValueError, RuntimeError) as exc:
				reply = {"ok": False, "error": str(exc)}
			self._reply(reply)

	def _dispatch(self, request: Any) -> dict[str, Any]:
		"""Execute one command and return the reply dict.

		Validation failures are either returned as {"ok": False, ...} or raised
		as ValueError, which handle() converts to the same error shape.
		"""
		if not isinstance(request, dict):
			return {"ok": False, "error": "command must be a JSON object"}

		command = request.get("cmd")
		state = self.server.router_state
		if command == "intercept":
			state.set_intercept(True)
			return {"ok": True, "mode": state.mode()}
		if command == "filter":
			protocol = request.get("proto")
			port = request.get("port")
			if port is not None:
				if isinstance(port, bool) or isinstance(port, float) and not port.is_integer():
					raise ValueError("port must be an integer")
				try:
					port = int(port)
				except (TypeError, ValueError) as exc:
					raise ValueError("port must be an integer") from exc
			return {"ok": True, "filter": state.set_filter(protocol, port)}
		if command == "list":
			return {"ok": True, "packets": [self._describe(packet_id, held) for packet_id, held in state.held_packets()]}
		if command == "show":
			packet_id = self._packet_id(request.get("id"))
			return {"ok": True, "packet": self._describe(packet_id, state.held_packet(packet_id), include_payload=True)}
		if command == "edit":
			packet_id = self._packet_id(request.get("id"))
			if "payload_hex" in request:
				try:
					payload = bytes.fromhex(request["payload_hex"])
				except (TypeError, ValueError) as exc:
					raise ValueError("payload_hex must contain valid hexadecimal") from exc
			elif isinstance(request.get("payload"), str):
				payload = request["payload"].encode("utf-8")
			else:
				raise ValueError("payload or payload_hex is required")
			held = state.held_packet(packet_id)
			details = packet_details(held.packet)
			if details.get("protocol") == "udp":
				edit_udp_payload(held.packet, payload, self.server.checksum_mode)
			elif details.get("protocol") == "tcp" and self.server.tcp_tracker is not None:
				self.server.tcp_tracker.edit_packet(held.packet, payload, self.server.resize_enabled, self.server.checksum_mode)
			else:
				raise ValueError("only UDP and tracked TCP packets can be edited")
			state.record("corrupted")
			self.server.router_log.write(held.packet, "edited", seen=held.seen)
			return {"ok": True, "packet": self._describe(packet_id, held, include_payload=True)}
		if command == "release":
			if request.get("id") == "all" or request.get("value") == "all":
				return self._release_all()
			return self._finish_held(self._packet_id(request.get("id")), "passed")
		if command == "drop":
			if "id" in request:
				return self._finish_held(self._packet_id(request.get("id")), "dropped")
			if "seconds" in request:
				if isinstance(request["seconds"], bool):
					raise ValueError("seconds must be a positive number")
				try:
					seconds = float(request["seconds"])
				except (TypeError, ValueError) as exc:
					raise ValueError("seconds must be a positive number") from exc
				state.set_drop(seconds=seconds)
			else:
				value = request.get("value")
				if isinstance(value, str) and value.endswith("s"):
					try:
						seconds = float(value[:-1])
					except ValueError as exc:
						raise ValueError("drop duration must be written as <seconds>s") from exc
					state.set_drop(seconds=seconds)
				else:
					if isinstance(value, bool):
						raise ValueError("drop count must be a positive integer")
					try:
						count = int(value)
					except (TypeError, ValueError) as exc:
						raise ValueError("drop count must be a positive integer") from exc
					if str(value) != str(count):
						raise ValueError("drop count must be a positive integer")
					state.set_drop(count=count)
			return {"ok": True, "mode": state.mode()}
		if command == "quit":
			state.update_settings(DEFAULTS)
			state.set_intercept(False)
			state.clear_drop()
			state.clear_stall()
			state.clear_reset()
			self._release_all()
			self._release_reordered()
			self._release_stalled()
			if self.server.stop_event is not None:
				self.server.stop_event.set()
			return {"ok": True, "mode": "pass", "stopping": True}
		# {"cmd": "stall", "value": seconds}: hold every matching packet for that
		# long, starting now, then release them all in arrival order.
		if command == "stall":
			seconds = request.get("value")
			# bool is a subclass of int, so float(True) would silently succeed; reject it.
			if isinstance(seconds, bool):
				raise ValueError("stall value must be a number of seconds")
			try:
				seconds = float(seconds)
			except (TypeError, ValueError) as exc:
				raise ValueError("stall value must be a number of seconds") from exc
			state.start_stall(seconds)
			return {"ok": True, "mode": state.mode(), "value": seconds}
		# {"cmd": "corrupt", "mode": "flip"|"flip-bad"|"rewrite", "value": percent,
		#  "old": text, "new": text}: corrupt that share of matching packets.
		# value defaults to 100; old/new are only used (and required) by rewrite.
		if command == "corrupt":
			old = request.get("old", "")
			new = request.get("new", "")
			if not isinstance(old, str) or not isinstance(new, str):
				raise ValueError("old and new must be text")
			percent = request.get("value", 100)
			# bool is a subclass of int, so float(True) would silently succeed; reject it.
			if isinstance(percent, bool):
				raise ValueError("corrupt value must be a number")
			try:
				percent = float(percent)
			except (TypeError, ValueError) as exc:
				raise ValueError("corrupt value must be a number") from exc
			# Validate the percentage before changing the mode, so a bad
			# command leaves the previous setup fully in place.
			if not 0 <= percent <= 100:
				raise ValueError("corrupt value must be between 0 and 100")
			state.set_corruption(request.get("mode", "flip"), old.encode("utf-8"), new.encode("utf-8"))
			state.update_settings({"corrupt": percent / 100})
			mode, old_bytes, new_bytes = state.corruption()
			return {"ok": True, "mode": state.mode(), "corruption": {"mode": mode, "old": old_bytes.decode("utf-8"), "new": new_bytes.decode("utf-8")}, "value": percent}
		# {"cmd": "set", <setting>: <value>, ...}: update several settings at once.
		if command == "set":
			# Everything except "cmd" is treated as a setting; state validates the keys/values.
			updates = {key: value for key, value in request.items() if key != "cmd"}
			if not updates:
				return {"ok": False, "error": "no settings supplied"}
			settings = state.update_settings(updates)
			return {"ok": True, "settings": settings}
		# {"cmd": "loss"|"delay"|"jitter"|"reorder"|"reorder_gap"|"bandwidth", "value": N}: shortcut for one setting.
		if command in _DIRECT_SETTINGS:
			if "value" not in request:
				return {"ok": False, "error": "value is required"}
			value = request["value"]
			# bool is a subclass of int, so float(True) would silently succeed; reject it.
			if isinstance(value, bool):
				raise ValueError(f"{command} value must be a number")
			try:
				value = float(value)
			except (TypeError, ValueError) as exc:
				raise ValueError(f"{command} value must be a number") from exc
			# Echo back the value as the client sent it (before any unit conversion).
			response_value = value
			if command in _PERCENT_COMMANDS:
				# Client sends a percent (e.g. 5); state stores a fraction (0.05).
				value /= 100
			# Return value is unused; the reply reports mode() and the echoed value instead.
			settings = state.update_settings({_DIRECT_SETTINGS[command]: value})
			return {"ok": True, "mode": state.mode(), "value": response_value}
		# {"cmd": "pass"}: reset all effects to defaults (packets pass untouched).
		if command == "pass":
			settings = state.update_settings(DEFAULTS)
			state.set_intercept(False)
			state.clear_drop()
			state.clear_stall()
			state.clear_reset()
			released = self._release_all()["released"] + self._release_reordered() + self._release_stalled()
			return {"ok": True, "mode": "pass", "settings": settings, "released": released}
		# {"cmd": "reset"}: arm a one-shot reset; the next matching TCP segment
		# is dropped and an RST is sent to each end of the connection.
		if command == "reset":
			state.arm_reset()
			return {"ok": True, "mode": state.mode(), "armed": True}
		# {"cmd": "stats"}: packet counters, current settings, and live effect
		# state for the dashboard (all additive; existing keys are unchanged).
		if command == "stats":
			corrupt_mode, corrupt_old, corrupt_new = state.corruption()
			return {
				"ok": True,
				"stats": state.stats(),
				"settings": state.settings(),
				"mode": state.mode(),
				"effects": {
					"corruption": {
						"mode": corrupt_mode,
						"old": corrupt_old.decode("utf-8", "replace"),
						"new": corrupt_new.decode("utf-8", "replace"),
					},
					"stall_remaining_s": round(state.stall_remaining(), 3),
					"reset_armed": state.reset_armed(),
					"held": state.held_count(),
				},
			}
		# {"cmd": "ping"}: liveness check; "pong" is the server's wall-clock time.
		if command == "ping":
			return {"ok": True, "mode": state.mode(), "pong": time.time()}
		return {"ok": False, "error": "unknown command"}

	@staticmethod
	def _packet_id(value: Any) -> int:
		if isinstance(value, bool):
			raise ValueError("packet id must be an integer")
		if isinstance(value, float) and not value.is_integer():
			raise ValueError("packet id must be an integer")
		try:
			packet_id = int(value)
		except (TypeError, ValueError) as exc:
			raise ValueError("packet id is required") from exc
		if packet_id < 1:
			raise ValueError("packet id must be positive")
		return packet_id

	def _describe(self, packet_id: int, held: Any, include_payload: bool = False) -> dict[str, Any]:
		details = packet_details(held.packet)
		if not include_payload:
			details.pop("payload_hex", None)
			details.pop("payload_text", None)
		return {"id": packet_id, "seen": held.seen, "age_ms": round((time.monotonic() - held.held_at) * 1000, 3), **details}

	def _finish_held(self, packet_id: int, action: str) -> dict[str, Any]:
		held = self.server.router_state.take_held(packet_id)
		if action == "passed":
			try:
				if self.server.tcp_tracker is not None:
					self.server.tcp_tracker.rewrite_packet(held.packet)
			except (ValueError, RuntimeError) as exc:
				held.packet.drop()
				self.server.router_state.record("dropped")
				self.server.router_log.write(held.packet, "dropped", seen=held.seen)
				return {"ok": False, "id": packet_id, "action": "dropped", "error": str(exc)}
			held.packet.accept()
		else:
			held.packet.drop()
		self.server.router_state.record(action)
		self.server.router_log.write(held.packet, action, seen=held.seen)
		return {"ok": True, "id": packet_id, "action": action}

	def _release_all(self) -> dict[str, Any]:
		held_packets = self.server.router_state.take_all_held()
		released = 0
		dropped = 0
		for _packet_id, held in held_packets:
			try:
				if self.server.tcp_tracker is not None:
					self.server.tcp_tracker.rewrite_packet(held.packet)
			except (ValueError, RuntimeError):
				held.packet.drop()
				self.server.router_state.record("dropped")
				self.server.router_log.write(held.packet, "dropped", seen=held.seen)
				dropped += 1
				continue
			held.packet.accept()
			self.server.router_state.record("passed")
			self.server.router_log.write(held.packet, "passed", seen=held.seen)
			released += 1
		return {"ok": True, "released": released, "dropped": dropped}

	def _release_reordered(self) -> int:
		"""Release every packet held back by the reorder effect; return the count."""
		if self.server.reorder_buffer is None:
			return 0
		return release(self.server.reorder_buffer.take_all(), self.server.router_state, self.server.router_log)

	def _release_stalled(self) -> int:
		"""Release every packet held by a stall; return the count."""
		if self.server.stall_buffer is None:
			return 0
		return release(self.server.stall_buffer.take_all(), self.server.router_state, self.server.router_log)

	def _reply(self, response: dict[str, Any]) -> None:
		"""Send one JSON object as a single newline-terminated line."""
		self.wfile.write((json.dumps(response) + "\n").encode("utf-8"))
		self.wfile.flush()


class ControlServer(socketserver.ThreadingTCPServer):
	"""TCP server that gives each client connection its own handler thread."""

	# Allow quick restarts without waiting for the old socket to leave TIME_WAIT.
	allow_reuse_address = True
	# Handler threads won't keep the process alive on shutdown.
	daemon_threads = True
	# Shared with every handler via self.server.router_state.
	router_state: RouterState

	def __init__(self, address: tuple[str, int], state: RouterState, router_log: RouterLog | None = None, stop_event: threading.Event | None = None, checksum_mode: str = "fix", tcp_tracker: TCPResizeTracker | None = None, resize_enabled: bool = False, reorder_buffer: ReorderBuffer | None = None, stall_buffer: ReorderBuffer | None = None) -> None:
		# Set before super().__init__ so it exists as soon as the socket is bound
		# and a client could connect.
		self.router_state = state
		self.router_log = router_log or RouterLog(None)
		self.stop_event = stop_event
		self.checksum_mode = checksum_mode
		self.tcp_tracker = tcp_tracker
		self.resize_enabled = resize_enabled
		self.reorder_buffer = reorder_buffer
		self.stall_buffer = stall_buffer
		super().__init__(address, ControlRequestHandler)