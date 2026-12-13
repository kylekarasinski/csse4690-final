from __future__ import annotations

import time
import threading
from dataclasses import dataclass, field
from typing import Any


def _raw_payload(packet: Any) -> bytes:
	if hasattr(packet, "get_payload"):
		return bytes(packet.get_payload())
	return bytes(packet)


def packet_details(packet: Any) -> dict[str, Any]:
	"""Return display-safe IPv4 transport metadata and payload for a queued packet."""
	raw = _raw_payload(packet)
	try:
		from scapy.layers.inet import IP, TCP, UDP
		dissection = IP(raw)
	except ImportError:
		return {"protocol": "unknown", "length": len(raw), "payload_hex": raw.hex()}
	if UDP in dissection:
		transport = dissection[UDP]
		protocol = "udp"
	elif TCP in dissection:
		transport = dissection[TCP]
		protocol = "tcp"
	else:
		return {"protocol": "other", "length": len(raw), "payload_hex": raw.hex()}
	payload = bytes(transport.payload)
	return {
		"protocol": protocol,
		"src": dissection.src,
		"src_port": transport.sport,
		"dst": dissection.dst,
		"dst_port": transport.dport,
		"length": len(raw),
		"payload_hex": payload.hex(),
		"payload_text": payload.decode("utf-8", errors="replace"),
		"summary": dissection.summary(),
	}


def edit_udp_payload(packet: Any, payload: bytes, checksum: str = "fix") -> None:
	"""Replace a UDP payload and update IP/UDP lengths and checksums."""
	try:
		from scapy.layers.inet import IP, UDP
		from scapy.packet import Raw
	except ImportError as exc:
		raise RuntimeError("UDP editing requires Scapy; install it with `pip install scapy`") from exc

	dissection = IP(_raw_payload(packet))
	if UDP not in dissection:
		raise ValueError("only UDP packets can be edited")
	if int(dissection.frag) != 0 or int(dissection.flags.MF):
		raise ValueError("fragmented UDP packets cannot be edited")
	transport = dissection[UDP]
	transport.remove_payload()
	if payload:
		transport.add_payload(Raw(load=payload))
	del dissection.len
	del dissection.chksum
	del transport.len
	del transport.chksum

	updated = bytes(dissection)
	if checksum == "break":
		# Flip one bit of the recomputed checksum so even checksum-less input becomes invalid.
		broken = IP(updated)
		broken[UDP].chksum ^= 1
		updated = bytes(broken)
	packet.set_payload(updated)


_SEQ_MOD = 1 << 32
_SEQ_MASK = _SEQ_MOD - 1


def _seq_at_or_after(sequence: int, boundary: int) -> bool:
	distance = (sequence - boundary) & _SEQ_MASK
	return distance < (_SEQ_MOD >> 1)


def _tcp_packet(packet: Any) -> tuple[Any, Any, bytes]:
	try:
		from scapy.layers.inet import IP, TCP
	except ImportError as exc:
		raise RuntimeError("TCP editing requires Scapy; install it with `pip install scapy`") from exc
	dissection = IP(_raw_payload(packet))
	if TCP not in dissection:
		raise ValueError("packet is not TCP")
	transport = dissection[TCP]
	return dissection, transport, bytes(transport.payload)


def _write_tcp(packet: Any, dissection: Any, transport: Any, payload: bytes, checksum: str = "fix") -> None:
	from scapy.layers.inet import IP, TCP
	from scapy.packet import Raw
	transport.remove_payload()
	if payload:
		transport.add_payload(Raw(load=payload))
	del dissection.len
	del dissection.chksum
	del transport.chksum
	updated = bytes(dissection)
	if checksum == "break":
		broken = IP(updated)
		broken[TCP].chksum ^= 1
		updated = bytes(broken)
	packet.set_payload(updated)


def transport_payload(packet: Any) -> bytes | None:
	"""Return the UDP or TCP payload bytes, or None for any other packet."""
	try:
		from scapy.layers.inet import IP, TCP, UDP
	except ImportError as exc:
		raise RuntimeError("Payload access requires Scapy; install it with `pip install scapy`") from exc
	dissection = IP(_raw_payload(packet))
	for layer in (UDP, TCP):
		if layer in dissection:
			return bytes(dissection[layer].payload)
	return None


def replace_payload_same_length(packet: Any, payload: bytes, checksum: str = "fix") -> None:
	"""Replace a UDP or TCP payload with one of the same length.

	Unlike TCPResizeTracker.edit_packet, this records nothing about the flow,
	so a TCP retransmission of the same segment goes through unchanged.
	checksum is "fix" (recompute) or "break" (leave it invalid).
	"""
	try:
		from scapy.layers.inet import IP, TCP, UDP
	except ImportError as exc:
		raise RuntimeError("Payload editing requires Scapy; install it with `pip install scapy`") from exc
	dissection = IP(_raw_payload(packet))
	if UDP in dissection:
		original = bytes(dissection[UDP].payload)
	elif TCP in dissection:
		original = bytes(dissection[TCP].payload)
	else:
		raise ValueError("only UDP and TCP payloads can be replaced")
	if len(payload) != len(original):
		raise ValueError("replacement payload must be the same length as the original")
	if UDP in dissection:
		edit_udp_payload(packet, payload, checksum)
	else:
		_write_tcp(packet, dissection, dissection[TCP], payload, checksum)


@dataclass
class _TcpEdit:
	original_seq: int
	original_payload: bytes
	replacement: bytes

	@property
	def original_end(self) -> int:
		return (self.original_seq + len(self.original_payload)) & _SEQ_MASK

	@property
	def delta(self) -> int:
		return len(self.replacement) - len(self.original_payload)


@dataclass
class _TcpFlow:
	forward_key: tuple[str, int, str, int]
	sack_permitted: bool = False
	timestamps_enabled: bool = False
	edits: list[_TcpEdit] = field(default_factory=list)
	forward_fin: bool = False
	reverse_fin: bool = False


class TCPResizeTracker:
	"""Translate edited client-to-server TCP sequence space and reverse ACKs.

	A flow is learned from its initial SYN. Edits must not overlap and exact
	retransmissions of an edited segment are replaced with the recorded payload.
	"""

	def __init__(self) -> None:
		self._lock = threading.RLock()
		self._flows: dict[tuple[str, int, str, int], tuple[_TcpFlow, bool]] = {}

	@staticmethod
	def _key(dissection: Any, transport: Any) -> tuple[str, int, str, int]:
		return (dissection.src, int(transport.sport), dissection.dst, int(transport.dport))

	def rewrite_packet(self, packet: Any) -> bool:
		"""Apply known sequence/ACK translations in place; return whether it was TCP."""
		try:
			from scapy.layers.inet import TCP
		except ImportError as exc:
			raise RuntimeError("TCP rewriting requires Scapy; install it with `pip install scapy`") from exc
		raw = _raw_payload(packet)
		from scapy.layers.inet import IP
		dissection = IP(raw)
		if TCP not in dissection:
			return False
		transport = dissection[TCP]
		key = self._key(dissection, transport)
		flags = int(transport.flags)
		with self._lock:
			if flags & 0x02 and not flags & 0x10:
				flow = _TcpFlow(key)
				option_names = {option[0] for option in transport.options}
				flow.sack_permitted = "SAckOK" in option_names
				flow.timestamps_enabled = "Timestamp" in option_names
				reverse = (key[2], key[3], key[0], key[1])
				self._flows[key] = (flow, True)
				self._flows[reverse] = (flow, False)
				return True
			entry = self._flows.get(key)
			if entry is None:
				return True
			flow, forward = entry
			if flags & 0x02 and flags & 0x10 and not forward:
				option_names = {option[0] for option in transport.options}
				flow.sack_permitted |= "SAckOK" in option_names
				flow.timestamps_enabled |= "Timestamp" in option_names
			if forward:
				original_seq = int(transport.seq)
				payload = bytes(transport.payload)
				for edit in flow.edits:
					wire_seq = (edit.original_seq + self._delta_before(flow, edit.original_seq)) & _SEQ_MASK
					if original_seq == wire_seq and payload == edit.replacement:
						return True
				for edit in flow.edits:
					if original_seq == edit.original_seq and payload == edit.original_payload:
						prior_delta = self._delta_before(flow, original_seq)
						transport.seq = (original_seq + prior_delta) & _SEQ_MASK
						_write_tcp(packet, dissection, transport, edit.replacement)
						return True
					if self._overlaps(original_seq, len(payload), edit.original_seq, len(edit.original_payload)):
						raise ValueError("TCP segment partially overlaps an edited segment; retransmit with original segmentation")
				offset = self._delta_before(flow, original_seq)
				if offset:
					transport.seq = (original_seq + offset) & _SEQ_MASK
					_write_tcp(packet, dissection, transport, payload)
				if flags & 0x01:
					flow.forward_fin = True
			else:
				ack = int(transport.ack)
				translated_ack = self._translate_ack(flow, ack)
				if translated_ack != ack:
					transport.ack = translated_ack
					_write_tcp(packet, dissection, transport, bytes(transport.payload))
				if flags & 0x01:
					flow.reverse_fin = True
			if flags & 0x04 or flow.forward_fin and flow.reverse_fin:
				self._flows.pop(flow.forward_key, None)
				self._flows.pop((flow.forward_key[2], flow.forward_key[3], flow.forward_key[0], flow.forward_key[1]), None)
		return True

	def edit_packet(self, packet: Any, payload: bytes, resize_enabled: bool, checksum: str = "fix") -> int:
		"""Edit one held forward TCP segment and register its sequence-space delta."""
		dissection, transport, original_payload = _tcp_packet(packet)
		key = self._key(dissection, transport)
		sequence = int(transport.seq)
		with self._lock:
			entry = self._flows.get(key)
			delta = len(payload) - len(original_payload)
			if entry is None or not entry[1]:
				if delta:
					raise ValueError("TCP resize requires the initial client SYN and a forward-direction segment")
				_write_tcp(packet, dissection, transport, payload, checksum)
				return 0
			if delta and not resize_enabled:
				raise ValueError("length-changing TCP edits require --resize")
			flow = entry[0]
			if delta and flow.sack_permitted:
				raise ValueError("disable TCP SACK on both endpoints before resizing payloads")
			if delta and flow.timestamps_enabled:
				raise ValueError("disable TCP timestamps on both endpoints before resizing payloads")
			if flow.edits and not _seq_at_or_after(sequence, flow.edits[-1].original_end):
				raise ValueError("TCP edits must be non-overlapping and in sequence order")
			prior_delta = self._delta_before(flow, sequence)
			flow.edits.append(_TcpEdit(sequence, original_payload, payload))
			transport.seq = (sequence + prior_delta) & _SEQ_MASK
			_write_tcp(packet, dissection, transport, payload, checksum)
			return len(payload) - len(original_payload)

	@staticmethod
	def _overlaps(first_start: int, first_length: int, second_start: int, second_length: int) -> bool:
		if first_length == 0 or second_length == 0:
			return False
		return ((first_start - second_start) & _SEQ_MASK) < second_length or ((second_start - first_start) & _SEQ_MASK) < first_length

	@staticmethod
	def _delta_before(flow: _TcpFlow, sequence: int) -> int:
		return sum(edit.delta for edit in flow.edits if _seq_at_or_after(sequence, edit.original_end))

	@staticmethod
	def _translate_ack(flow: _TcpFlow, acknowledgement: int) -> int:
		prior_delta = 0
		for edit in flow.edits:
			wire_start = (edit.original_seq + prior_delta) & _SEQ_MASK
			wire_end = (wire_start + len(edit.replacement)) & _SEQ_MASK
			if _seq_at_or_after(acknowledgement, wire_end):
				prior_delta += edit.delta
			elif _seq_at_or_after(acknowledgement, wire_start):
				acknowledged_bytes = (acknowledgement - wire_start) & _SEQ_MASK
				return (edit.original_seq + min(acknowledged_bytes, len(edit.original_payload))) & _SEQ_MASK
			else:
				break
		return (acknowledgement - prior_delta) & _SEQ_MASK