#!/usr/bin/env python3
"""Chaos Router control interface.

A separate program on the management network. It sends one JSON command per
line over TCP to the router's control port, prints each acknowledgment, shows
live router statistics, and pings the router so a dead or unreachable router is
flagged. Standard library only: copy this one file to the control machine.

Transport (confirmed): TCP, newline-delimited JSON, one reply line per command.
Router management address 10.0.9.1, port 9003; control machine 10.0.9.4.
The router must be started with --control-host 10.0.9.1.

  python control_cli.py --host 10.0.9.1                 interactive shell
  python control_cli.py --host 10.0.9.1 loss 20         one command, then exit
  python control_cli.py --host 10.0.9.1 --script control/demo_script.txt
  python control_cli.py --host 10.0.9.1 --watch         live stats dashboard

Exit status: 0 = acknowledged ok, 1 = router rejected / bad command,
2 = router unreachable.

ADDING A NEW ROUTER EFFECT (read this when the router grows a command)
  1. Easiest, no code: in the shell type  `send <cmd> key=value ...`, e.g.
     `send reorder value=3` or `send corrupt mode=flip`. It sends exactly
     {"cmd": "<cmd>", key: value, ...} (values are read as JSON when possible)
     and prints whatever the router answers. `json {...}` sends a raw object.
  2. To give it a proper typed command with validation and help, add ONE line
     to COMMANDS below, e.g.
         value_cmd("bandwidth", "<kbps>", "limit forwarding rate", "kbps", positive=True),
     or no_args("name", "what it does") for commands without arguments.
  The router replying `unknown command` is reported as "router build does not
  implement it yet", so the CLI never needs to know which effects exist.
"""
from __future__ import annotations

import argparse
import errno
import json
import math
import os
import socket
import sys
import threading
import time
from datetime import datetime
from typing import Any, Callable, Dict, List, Optional, Tuple

try:
    import readline
except ImportError:  # pragma: no cover
    readline = None  # type: ignore[assignment]

DEFAULT_HOST = "10.0.9.1"
DEFAULT_PORT = 9003
PROMPT = "chaos> "


class UsageError(ValueError):
    """The typed command is malformed; nothing was sent."""


class LinkError(Exception):
    """The router could not be reached, or it stopped answering."""


# ------------------------------------------------------------- command table --

def _num(text: str, label: str, lo: float = 0, hi: Optional[float] = None, positive: bool = False,
         integer: bool = False) -> Any:
    try:
        value = float(text)
    except ValueError:
        raise UsageError("%s must be a number, got '%s'" % (label, text))
    if not math.isfinite(value):
        raise UsageError("%s must be a finite number" % label)
    if integer and not value.is_integer():
        raise UsageError("%s must be a whole number, got '%s'" % (label, text))
    if positive and value <= 0:
        raise UsageError("%s must be greater than 0" % label)
    if value < lo:
        raise UsageError("%s must be at least %g" % (label, lo))
    if hi is not None and value > hi:
        raise UsageError("%s must be at most %g" % (label, hi))
    return int(value) if value.is_integer() else value


class Cmd:
    def __init__(self, name: str, usage: str, text: str, build: Callable[[List[str], str], Dict[str, Any]],
                 confirm: bool = False) -> None:
        self.name, self.usage, self.text, self.build, self.confirm = name, usage, text, build, confirm


def no_args(name: str, text: str, confirm: bool = False) -> Cmd:
    def build(args: List[str], line: str) -> Dict[str, Any]:
        if args:
            raise UsageError("usage: " + name)
        return {"cmd": name}
    return Cmd(name, name, text, build, confirm)


def value_cmd(name: str, usage: str, text: str, label: str, lo: float = 0, hi: Optional[float] = None,
              positive: bool = False, integer: bool = False) -> Cmd:
    """A command with one number, sent as {"cmd": name, "value": number}."""
    def build(args: List[str], line: str) -> Dict[str, Any]:
        if len(args) != 1:
            raise UsageError("usage: %s %s" % (name, usage))
        return {"cmd": name, "value": _num(args[0], label, lo, hi, positive, integer)}
    return Cmd(name, "%s %s" % (name, usage), text, build)


def _id(text: str) -> int:
    return _num(text.lstrip("#"), "packet id", 1, integer=True)


def _drop(args: List[str], line: str) -> Dict[str, Any]:
    if len(args) != 1:
        raise UsageError("usage: drop <n> | drop <seconds>s | drop #<id>")
    word = args[0]
    if word.startswith("#"):
        return {"cmd": "drop", "id": _id(word)}
    if word.endswith("s"):
        return {"cmd": "drop", "value": "%gs" % _num(word[:-1], "drop seconds", positive=True)}
    return {"cmd": "drop", "value": _num(word, "drop count", 1, integer=True)}


def _show(args: List[str], line: str) -> Dict[str, Any]:
    if len(args) != 1:
        raise UsageError("usage: show <id>")
    return {"cmd": "show", "id": _id(args[0])}


def _release(args: List[str], line: str) -> Dict[str, Any]:
    if len(args) != 1:
        raise UsageError("usage: release <id> | release all")
    return {"cmd": "release", "id": "all" if args[0].lower() == "all" else _id(args[0])}


def _edit(args: List[str], line: str) -> Dict[str, Any]:
    pieces = line.split(None, 2)
    if len(pieces) < 3:
        raise UsageError("usage: edit <id> <text> | edit <id> hex:<hex>")
    packet_id, body = _id(pieces[1]), pieces[2]
    if body.startswith("hex:"):
        try:
            bytes.fromhex(body[4:].strip())
        except ValueError:
            raise UsageError("hex payload must be valid hexadecimal")
        return {"cmd": "edit", "id": packet_id, "payload_hex": body[4:].strip()}
    return {"cmd": "edit", "id": packet_id, "payload": body}


def _filter(args: List[str], line: str) -> Dict[str, Any]:
    request: Dict[str, Any] = {"cmd": "filter"}
    for token in args:
        if token.lower() == "clear":
            continue
        key, sep, val = token.partition("=")
        key = key.lower()
        if not sep or key not in ("proto", "port") or not val:
            raise UsageError("usage: filter [proto=udp|tcp] [port=N] | filter clear")
        if key == "proto":
            if val.lower() not in ("udp", "tcp"):
                raise UsageError("proto must be udp or tcp")
            request["proto"] = val.lower()
        else:
            request["port"] = _num(val, "port", 1, 65535, integer=True)
    return request


def _corrupt(args: List[str], line: str) -> Dict[str, Any]:
    """corrupt flip|flip-bad [percent] | corrupt rewrite <old> <new> [percent]; percent defaults to 100."""
    if not args or args[0] not in ("flip", "flip-bad", "rewrite"):
        raise UsageError("usage: corrupt flip|flip-bad [percent] | corrupt rewrite <old> <new> [percent]")
    if args[0] == "rewrite":
        if len(args) not in (3, 4) or len(args[1].encode()) != len(args[2].encode()):
            raise UsageError("usage: corrupt rewrite <old> <new> [percent]   (same length)")
        request: Dict[str, Any] = {"cmd": "corrupt", "mode": "rewrite", "old": args[1], "new": args[2]}
        rest = args[3:]
    else:
        if len(args) > 2:
            raise UsageError("usage: corrupt %s [percent]" % args[0])
        request = {"cmd": "corrupt", "mode": args[0]}
        rest = args[1:]
    if rest:
        request["value"] = _num(rest[0], "corrupt percent", 0, 100)
    return request


def _stall(args: List[str], line: str) -> Dict[str, Any]:
    if len(args) != 1:
        raise UsageError("usage: stall <seconds>")
    word = args[0][:-1] if args[0].endswith("s") else args[0]
    return {"cmd": "stall", "value": _num(word, "stall seconds", positive=True)}


# One line per router command. Add new effects here (see the module docstring).
COMMANDS: List[Cmd] = [
    no_args("pass", "forward everything untouched; clears effects, releases held packets"),
    value_cmd("loss", "<percent 0-100>", "drop each packet with this probability", "loss percent", 0, 100),
    value_cmd("delay", "<ms>", "hold each packet, then forward after this delay", "delay ms"),
    value_cmd("jitter", "<ms>", "add a random extra 0..N ms to each delay", "jitter ms"),
    Cmd("drop", "drop <n> | <seconds>s | #<id>", "discard next n packets, all for N seconds, or held packet #id", _drop),
    value_cmd("reorder", "<percent 0-100>", "hold back this share of packets so later ones overtake them", "reorder percent", 0, 100),
    value_cmd("reorder_gap", "<n>", "how many later packets pass a held one (default 2)", "reorder gap", 1, integer=True),
    Cmd("corrupt", "corrupt flip|flip-bad [%] | rewrite <old> <new> [%]", "alter this share of matching packets (default 100%)", _corrupt),
    value_cmd("bandwidth", "<kbps>", "cap the link speed (0 = no cap); queued packets wait, a full queue drops", "kbps"),
    Cmd("stall", "stall <seconds>", "hold matching packets for N seconds, then release in order", _stall),
    no_args("reset", "end the next matching TCP connection: drop its next packet, send an RST to both ends"),
    no_args("intercept", "hold matching packets instead of forwarding"),
    Cmd("filter", "filter [proto=udp|tcp] [port=N] | clear", "limit which packets effects apply to", _filter),
    no_args("list", "show held packets"),
    Cmd("show", "show <id>", "headers and payload of a held packet", _show),
    Cmd("edit", "edit <id> <text> | hex:<hex>", "replace a held packet's payload", _edit),
    Cmd("release", "release <id> | all", "forward held packet(s)", _release),
    no_args("stats", "router counters and current settings"),
    no_args("ping", "health check: the router replies with its mode"),
    no_args("quit", "STOP THE ROUTER (asks first; `exit` leaves only this program)", confirm=True),
]
BY_NAME = {c.name: c for c in COMMANDS}

LOCAL_HELP = [
    ("send <cmd> [key=value ...]", "send ANY command to the router, even one this CLI doesn't know yet"),
    ("json {...}", "send a raw JSON object"),
    ("status", "control link and health-check state"),
    ("watch [seconds]", "live stats dashboard until Ctrl-C"),
    ("reconnect", "drop and re-open the control connection"),
    ("raw on|off", "show the exact JSON sent and received"),
    ("results", "basic statistics for this run: per-stream GOOD/BAD/NO REPORT, delay, jitter, router counters"),
    ("logs", "where every log of this run lives (set with --logs DIR)"),
    ("sleep <s> | echo <text> | pause [text]", "scripting helpers"),
    ("exit", "leave this program; the router keeps running"),
]


# ----------------------------------------------------------- run statistics --
# Read from the logs the apps and router write (--logs DIR), not from the router:
# only vm1 knows what was sent and only vm2 knows what arrived.

LOG_FILES = [
    ("client.jsonl", "vm1 clients: every message sent and the GOOD/BAD/NO REPORT verdict for it"),
    ("server.jsonl", "vm2 server: every message received, hash check, arrival time"),
    ("router.jsonl", "router: one record per packet decision (passed, dropped, delayed, ...)"),
    ("udp.out", "vm1 UDP client console output"),
    ("tcp.out", "vm1 TCP client console output"),
    ("server.out", "vm2 server console output"),
    ("router.out", "router console output"),
]


def _read_jsonl(path: str) -> List[Dict[str, Any]]:
    rows = []
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            for line in f:
                try:
                    rows.append(json.loads(line))
                except ValueError:
                    continue  # a line still being written
    except OSError:
        pass
    return rows


def log_lines(log_dir: str) -> List[str]:
    out = ["logs for this run: %s" % os.path.abspath(log_dir)]
    for name, text in LOG_FILES:
        path = os.path.join(log_dir, name)
        if os.path.exists(path):
            out.append("  %-13s %8.1f kB  %s" % (name, os.path.getsize(path) / 1000, text))
    if len(out) == 1:
        out.append("  (no log files there yet)")
    out.append("analyse afterwards: python analysis/compare.py --client %s --server %s --router %s" % tuple(
        os.path.join(log_dir, n) for n in ("client.jsonl", "server.jsonl", "router.jsonl")))
    return out


def run_stats(log_dir: str) -> List[Dict[str, Any]]:
    """One entry per client run: counts of verdicts plus delay and jitter of intact messages."""
    runs: Dict[str, Dict[str, Any]] = {}
    for r in _read_jsonl(os.path.join(log_dir, "client.jsonl")):
        run = r.get("run")
        if not run:
            continue
        st = runs.setdefault(run, {"run": run, "proto": r.get("proto"), "sent": 0, "verdict": {}, "error": None})
        event = r.get("event")
        if event == "sent":
            st["sent"] += 1
        elif event in ("report", "no_report") and r.get("seq") is not None:
            # First verdict per message, as the client counts it.
            st["verdict"].setdefault(r["seq"], r.get("verdict") if event == "report" else "NO REPORT")
        elif event == "send_error":
            st["error"] = r.get("error")
    delays: Dict[str, List[Tuple[int, float]]] = {}
    for r in _read_jsonl(os.path.join(log_dir, "server.jsonl")):
        if r.get("event") == "recv" and r.get("verdict") == "GOOD" and r.get("run") in runs:
            try:
                delays.setdefault(r["run"], []).append((r["seq"], (r["recv_at"] - r["sent_at"]) * 1000))
            except (KeyError, TypeError):
                continue
    # Router side: packets it dropped, and TCP segments that carry data already
    # sent once (a re-send; TCP often merges several lost segments into one).
    dropped: Dict[str, int] = {}
    resent: Dict[str, int] = {}
    flows: Dict[Any, List[int]] = {}  # source port -> [first seq, highest byte sent]
    for r in _read_jsonl(os.path.join(log_dir, "router.jsonl")):
        run = r.get("run")
        if run not in runs:
            continue
        if r.get("action") == "dropped":
            dropped[run] = dropped.get(run, 0) + 1
        if r.get("proto") == "tcp" and r.get("payload_len", 0) > 0 and "tcp_seq" in r:
            flow = flows.setdefault(r.get("sport"), [r["tcp_seq"], 0])
            start = (r["tcp_seq"] - flow[0]) % (1 << 32)
            if start < flow[1]:  # counted even if the router dropped this re-send too
                resent[run] = resent.get(run, 0) + 1
            flow[1] = max(flow[1], start + r["payload_len"])
    out = []
    for run, st in runs.items():
        v = list(st["verdict"].values())
        d = [ms for _, ms in sorted(delays.get(run, []))]
        out.append({
            "run": run, "proto": st["proto"], "sent": st["sent"],
            "good": v.count("GOOD"), "bad": v.count("BAD"), "no_report": v.count("NO REPORT"),
            "waiting": max(0, st["sent"] - len(v)),  # a message whose send failed still times out as NO REPORT
            "delay_ms": sum(d) / len(d) if d else None,
            "jitter_ms": sum(abs(b - a) for a, b in zip(d, d[1:])) / (len(d) - 1) if len(d) > 1 else None,
            "max_delay_ms": max(d) if d else None,
            "router_dropped": dropped.get(run, 0),
            "resent": resent.get(run, 0) if st["proto"] == "tcp" else None,
            "error": st["error"],
        })
    return out


def stats_lines(log_dir: str) -> List[str]:
    rows = run_stats(log_dir)
    if not rows:
        return ["no client runs logged in %s yet" % os.path.abspath(log_dir)]
    fmt = lambda x: "%.1f" % x if x is not None else "-"
    out = ["  %-17s %-5s %6s %6s %5s %9s %7s %7s  |  %8s %8s  |  %8s %8s %9s" % (
        "run", "proto", "sent", "GOOD", "BAD", "NO REPORT", "waiting", "lost %",
        "dropped", "re-sent", "delay ms", "worst ms", "jitter ms")]
    for r in rows:
        decided = r["sent"] - r["waiting"]
        out.append("  %-17s %-5s %6d %6d %5d %9d %7d %7s  |  %8d %8s  |  %8s %8s %9s" % (
            r["run"], r["proto"], r["sent"], r["good"], r["bad"], r["no_report"], r["waiting"],
            "%.1f" % (100.0 * r["no_report"] / decided) if decided else "-",
            r["router_dropped"], "-" if r["resent"] is None else r["resent"],
            fmt(r["delay_ms"]), fmt(r["max_delay_ms"]), fmt(r["jitter_ms"])))
        if r["proto"] == "tcp" and r["router_dropped"] and not r["no_report"]:
            out.append("      tcp: the router dropped %d packet(s); TCP sent the missing data again (%d time(s)) until it "
                       "got through, so no message was lost, only delayed (worst %s ms)." % (
                           r["router_dropped"], r["resent"] or 0, fmt(r["max_delay_ms"])))
        if r["error"]:
            out.append("      %s stream ended: %s" % (r["proto"], r["error"]))
    out.append("  messages (vm1 reports): GOOD = arrived intact; BAD = arrived damaged; NO REPORT = never arrived; "
               "waiting = no verdict yet.")
    out.append("  router: dropped = packets it threw away; re-sent = TCP segments sent again after that (UDP never re-sends).")
    out.append("  delay, worst and jitter: vm1 -> vm2 one-way, over intact messages only.")
    return out


class Parsed:
    def __init__(self, name: str, request: Dict[str, Any], confirm: bool = False) -> None:
        self.name, self.request, self.confirm = name, request, confirm


def _json_or_text(text: str) -> Any:
    try:
        return json.loads(text)
    except ValueError:
        return text


def parse_command(line: str) -> Parsed:
    """Turn one typed line into the JSON request the router expects."""
    parts = line.split()
    if not parts:
        raise UsageError("empty command")
    name, args = parts[0].lower(), parts[1:]
    if name == "send":
        if not args:
            raise UsageError("usage: send <cmd> [key=value ...]")
        request: Dict[str, Any] = {"cmd": args[0]}
        for token in args[1:]:
            key, sep, val = token.partition("=")
            if not sep or not key:
                raise UsageError("send arguments must look like key=value, got '%s'" % token)
            request[key] = _json_or_text(val)
        return Parsed(args[0], request)
    if name == "json":
        try:
            request = json.loads(line.split(None, 1)[1])
        except (IndexError, ValueError):
            raise UsageError("usage: json {\"cmd\": \"...\", ...}")
        if not isinstance(request, dict) or "cmd" not in request:
            raise UsageError("json must be an object with a \"cmd\" field")
        return Parsed(str(request["cmd"]), request)
    cmd = BY_NAME.get(name)
    if cmd is None:
        raise UsageError("unknown command '%s'. Type `help`, or use `send %s ...` to try it on the router" % (parts[0], parts[0]))
    return Parsed(name, cmd.build(args, line), cmd.confirm)


# --------------------------------------------------------------------- output --

class Console:
    """Thread-safe output; background messages repaint the prompt cleanly."""

    def __init__(self, color: Optional[bool] = None) -> None:
        self.tty = sys.stdout.isatty()
        if color is None:
            color = self.tty and not os.environ.get("NO_COLOR")
        self.color = bool(color)
        self.lock = threading.Lock()
        self.prompt_active = False

    def paint(self, text: str, code: str) -> str:
        return "\x1b[%sm%s\x1b[0m" % (code, text) if self.color else text

    def say(self, text: str = "") -> None:
        with self.lock:
            repaint = self.prompt_active and self.tty
            if repaint:
                sys.stdout.write("\r\x1b[K")
            sys.stdout.write(text + "\n")
            if repaint:
                sys.stdout.write(PROMPT + (readline.get_line_buffer() if readline else ""))
            sys.stdout.flush()


def now_stamp() -> str:
    return datetime.now().strftime("%H:%M:%S.%f")[:-3]


def g(value: Any) -> str:
    """Show 20.0 as 20."""
    return "%g" % value if isinstance(value, (int, float)) and not isinstance(value, bool) else str(value)


def fmt_settings(settings: Dict[str, Any]) -> str:
    bits = []
    for key, val in settings.items():
        if key in ("loss", "reorder", "corrupt") and isinstance(val, (int, float)):
            bits.append("%s %s%%" % (key, g(float(val) * 100)))
        elif key.endswith("_ms"):
            bits.append("%s %s ms" % (key[:-3], g(val)))
        else:
            bits.append("%s %s" % (key, g(val)))
    return "   ".join(bits)


def mode_of(settings: Dict[str, Any]) -> str:
    active = [k[:-3] if k.endswith("_ms") else k for k, v in settings.items() if v]
    return "+".join(active) or "pass"


def describe_sent(parsed: Parsed) -> str:
    bits = [parsed.name]
    for key, val in parsed.request.items():
        if key == "cmd":
            continue
        if key == "value":
            bits.append(g(val))
        elif key == "id":
            bits.append(str(val) if val == "all" else "#%s" % val)
        else:
            text = g(val) if not isinstance(val, (dict, list)) else json.dumps(val)
            bits.append("%s=%s" % (key, text if len(text) <= 40 else text[:37] + "..."))
    return " ".join(bits)


def packet_row(p: Dict[str, Any]) -> str:
    return "#%-4s %-5s %s:%s -> %s:%s len=%s age=%.0f ms" % (
        p.get("id"), p.get("protocol", "?"), p.get("src", "?"), p.get("src_port", "?"),
        p.get("dst", "?"), p.get("dst_port", "?"), p.get("length", "?"), float(p.get("age_ms", 0)))


def reply_summary(request: Dict[str, Any], reply: Dict[str, Any]) -> str:
    """Router's answer as key=value pairs; works for commands added later."""
    skip = {"ok", "packets", "packet", "stats", "settings", "pong"}
    bits = []
    for key, val in reply.items():
        if key in skip:
            continue
        bits.append("%s=%s" % (key, g(val) if not isinstance(val, (dict, list)) else json.dumps(val)))
    if request["cmd"] == "list":
        bits.append("%d held packet(s)" % len(reply.get("packets", [])))
    return "   ".join(bits)


def detail_lines(request: Dict[str, Any], reply: Dict[str, Any]) -> List[str]:
    lines = ["    " + packet_row(p) for p in reply.get("packets", [])]
    packet = reply.get("packet")
    if isinstance(packet, dict):
        lines.append("    " + packet_row(packet))
        if "payload_text" in packet:
            lines.append("    text: %r" % packet["payload_text"])
            lines.append("    hex:  %s%s" % (packet.get("payload_hex", "")[:128],
                                              "..." if len(packet.get("payload_hex", "")) > 128 else ""))
    if "stats" in reply:
        lines.append("    counters  " + "  ".join("%s %s" % kv for kv in reply["stats"].items()))
    if "settings" in reply:
        lines.append("    settings  " + fmt_settings(reply["settings"]))
    return lines


def hint_for(request: Dict[str, Any], reply: Dict[str, Any]) -> Optional[str]:
    if reply.get("error") == "unknown command":
        return ("the router build in use does not implement '%s' yet. Nothing is wrong with the "
                "CLI; once the router handles it, the same command works." % request["cmd"])
    return None


# ----------------------------------------------------------------------- link --

def explain_connect_error(exc: BaseException, host: str, port: int) -> str:
    where = "%s:%d" % (host, port)
    if isinstance(exc, socket.gaierror):
        return "cannot resolve '%s'. Use the router's management IP (plan: %s)" % (host, DEFAULT_HOST)
    if isinstance(exc, ConnectionRefusedError):
        return ("connection refused by %s. The host is up but nothing is listening on that port. "
                "Is chaos.py running, and was it started with --control-host <router management IP>? "
                "(its default binds to 127.0.0.1 only)" % where)
    if isinstance(exc, socket.timeout):
        return ("timed out connecting to %s. Check the management network: router NIC %s, this machine "
                "on 10.0.9.4/24, cables or VM network, firewall" % (where, DEFAULT_HOST))
    if getattr(exc, "errno", None) in (errno.ENETUNREACH, errno.EHOSTUNREACH):
        return "no route to %s. This machine needs a management NIC on 10.0.9.0/24 (plan: 10.0.9.4)" % where
    return "cannot connect to %s: %s" % (where, getattr(exc, "strerror", None) or exc)


class RouterLink:
    """One TCP connection: send one JSON line, read one reply line.

    Connects lazily, so a command typed after the router came back just works.
    A failed command is never silently re-sent.
    """

    def __init__(self, host: str, port: int, timeout: float = 3.0) -> None:
        self.host, self.port, self.timeout = host, port, timeout
        self._lock = threading.Lock()
        self._sock: Optional[socket.socket] = None
        self._rfile: Any = None

    @property
    def connected(self) -> bool:
        return self._sock is not None

    def close(self) -> None:
        with self._lock:
            self._close_locked()

    def _close_locked(self) -> None:
        for obj in (self._rfile, self._sock):
            try:
                if obj is not None:
                    obj.close()
            except OSError:
                pass
        self._rfile = self._sock = None

    def request(self, payload: Dict[str, Any]) -> Tuple[Dict[str, Any], float]:
        """Send one command; return (reply, round-trip ms)."""
        data = (json.dumps(payload) + "\n").encode("utf-8")
        with self._lock:
            if self._sock is None:
                try:
                    sock = socket.create_connection((self.host, self.port), timeout=self.timeout)
                except OSError as exc:
                    raise LinkError(explain_connect_error(exc, self.host, self.port)) from exc
                sock.settimeout(self.timeout)
                self._sock, self._rfile = sock, sock.makefile("rb")
            start = time.perf_counter()
            try:
                self._sock.sendall(data)  # type: ignore[union-attr]
                line = self._rfile.readline(1 << 20)
            except socket.timeout:
                self._close_locked()
                raise LinkError("no reply from the router within %gs. The command may or may not have been "
                                "applied; run `stats` to check" % self.timeout)
            except OSError as exc:
                self._close_locked()
                raise LinkError("connection to the router was lost (%s). The command may or may not have "
                                "been applied; the next command reconnects" % (exc.strerror or exc))
            rtt = (time.perf_counter() - start) * 1000
            if not line:
                self._close_locked()
                raise LinkError("the router closed the connection (stopped or restarted). The next command reconnects")
            try:
                reply = json.loads(line)
            except ValueError:
                self._close_locked()
                raise LinkError("the router sent a reply that is not valid JSON")
            if not isinstance(reply, dict):
                self._close_locked()
                raise LinkError("the router sent a reply that is not a JSON object")
            return reply, rtt


# -------------------------------------------------------------------- monitor --

class Monitor(threading.Thread):
    """Background health check on its own connection, plus an optional live stats line."""

    def __init__(self, link: RouterLink, console: Console, ping_interval: float, stats_interval: float,
                 fail_after: int = 2, on_recover: Any = None) -> None:
        super().__init__(name="control-monitor", daemon=True)
        self.link, self.console = link, console
        self.ping_interval, self.stats_interval = ping_interval, stats_interval
        self.fail_after = max(1, fail_after)
        self.on_recover = on_recover
        self.healthy: Optional[bool] = None
        self.misses = 0
        self.last_rtt: Optional[float] = None
        self.last_mode: Optional[str] = None
        self.last_ok: Optional[float] = None
        self.stats_quiet = False
        self._halt = threading.Event()
        self._stats_down = False
        self._prev: Optional[Tuple[float, Dict[str, Any]]] = None

    def stop(self) -> None:
        self._halt.set()
        self.link.close()

    def expect_down(self) -> None:
        """The operator stopped the router on purpose: don't raise an alarm."""
        self.healthy, self.misses = False, self.fail_after

    def run(self) -> None:
        next_ping = next_stats = time.monotonic()
        while not self._halt.is_set():
            tick = time.monotonic()
            if self.ping_interval > 0 and tick >= next_ping:
                self.check()
                next_ping = time.monotonic() + self.ping_interval
            if self.stats_interval > 0 and tick >= next_stats:
                self.poll_stats()
                next_stats = time.monotonic() + self.stats_interval
            self._halt.wait(0.05)

    def check(self) -> bool:
        reason = ""
        try:
            reply, rtt = self.link.request({"cmd": "ping"})
            ok = reply.get("ok") is True
            if not ok:
                reason = "router answered: %s" % reply.get("error", reply)
        except LinkError as exc:
            ok, reason = False, str(exc)
        c = self.console
        if ok:
            self.last_rtt, self.last_mode, self.last_ok = rtt, reply.get("mode"), time.time()
            if self.healthy is False:
                c.say(c.paint("[%s] [health] router is back UP (mode=%s, %.1f ms)" % (now_stamp(), self.last_mode, rtt), "32"))
                if self.on_recover:
                    self.on_recover()
            self.healthy, self.misses = True, 0
            return True
        self.misses += 1
        if self.healthy is not False:
            if self.misses >= self.fail_after:
                self.healthy = False
                c.say(c.paint("[%s] [health] ROUTER NOT RESPONDING after %d missed ping(s): %s"
                              % (now_stamp(), self.misses, reason), "1;31"))
            else:
                c.say(c.paint("[%s] [health] ping failed (%d/%d): %s"
                              % (now_stamp(), self.misses, self.fail_after, reason), "33"))
        return False

    def poll_stats(self) -> None:
        try:
            reply, _ = self.link.request({"cmd": "stats"})
        except LinkError as exc:
            if not self._stats_down and not self.stats_quiet:
                self.console.say("[%s] [stats] unavailable: %s" % (now_stamp(), exc))
            self._stats_down = True
            return
        self._stats_down = False
        counters, t = reply.get("stats", {}), time.monotonic()
        rate = ""
        if self._prev and t > self._prev[0]:
            rate = " | %.1f pkt/s" % max((counters.get("seen", 0) - self._prev[1].get("seen", 0)) / (t - self._prev[0]), 0.0)
        self._prev = (t, counters)
        if not self.stats_quiet:
            self.console.say("[%s] [stats] %s%s | %s" % (now_stamp(), " ".join("%s=%s" % kv for kv in counters.items()),
                                                         rate, fmt_settings(reply.get("settings", {}))))

    def describe(self) -> str:
        if self.healthy is None:
            return "unknown (no ping answered yet)"
        if self.healthy:
            return "UP   mode=%s   last ping %.1f ms, %.0f s ago" % (
                self.last_mode, self.last_rtt or 0, time.time() - (self.last_ok or time.time()))
        return "DOWN (%d consecutive missed ping(s))" % self.misses


# -------------------------------------------------------------------- session --

class Session:
    def __init__(self, args: Any, console: Console, link: RouterLink, monitor: Optional[Monitor] = None) -> None:
        self.args, self.console, self.link, self.monitor = args, console, link, monitor
        self.raw = bool(getattr(args, "raw", False))
        self.exit_requested = False

    def send(self, parsed: Parsed) -> int:
        c = self.console
        if parsed.confirm and not self._confirm_quit():
            c.say("not sent: router left running")
            return 0
        if self.raw:
            c.say("  >> " + json.dumps(parsed.request))
        try:
            reply, rtt = self.link.request(parsed.request)
        except LinkError as exc:
            c.say("[%s] %s  %s" % (now_stamp(), c.paint("LINK ERROR", "1;31"), exc))
            return 2
        if self.raw:
            c.say("  << " + json.dumps(reply))
        sent = describe_sent(parsed)
        if reply.get("ok") is True:
            c.say("[%s] %s  %s -> %s   (ack in %.1f ms)" % (
                now_stamp(), c.paint("ACK", "1;32"), sent, reply_summary(parsed.request, reply) or "ok", rtt))
            for line in detail_lines(parsed.request, reply):
                c.say(line)
            if parsed.request["cmd"] == "quit":
                self.link.close()
                if self.monitor:
                    self.monitor.expect_down()
            return 0
        c.say("[%s] %s  %s -> router says: %s   (%.1f ms)" % (
            now_stamp(), c.paint("REJECTED", "1;31"), sent, reply.get("error", reply), rtt))
        note = hint_for(parsed.request, reply)
        if note:
            c.say("    note: " + note)
        return 1

    def _confirm_quit(self) -> bool:
        if getattr(self.args, "yes", False):
            return True
        if not sys.stdin.isatty():
            self.console.say("refusing to stop the router without confirmation; pass --yes to allow it")
            return False
        try:
            return input("Stop the router (restores pass mode, exits chaos.py)? [y/N] ").strip().lower() in ("y", "yes")
        except (EOFError, KeyboardInterrupt):
            return False

    def execute(self, line: str) -> int:
        line = line.strip()
        if not line or line.startswith("#"):
            return 0
        word, _, rest = line.partition(" ")
        word = word.lower()
        c = self.console
        if word in ("exit", "bye"):
            self.exit_requested = True
            return 0
        if word in ("help", "?"):
            self.print_help(rest.strip().lower())
            return 0
        if word == "status":
            c.say("target   %s:%d (%s)" % (self.link.host, self.link.port, "connected" if self.link.connected else "not connected"))
            c.say("health   %s" % (self.monitor.describe() if self.monitor else "health check not running"))
            return 0
        if word == "reconnect":
            self.link.close()
            return self.send(Parsed("ping", {"cmd": "ping"}))
        if word == "raw":
            self.raw = rest.strip().lower() != "off"
            c.say("raw JSON display %s" % ("on" if self.raw else "off"))
            return 0
        if word == "echo":
            c.say(rest)
            return 0
        if word in ("results", "logs"):
            log_dir = getattr(self.args, "logs", None)
            if not log_dir:
                c.say("no log directory known: start the CLI with --logs DIR (scripts/live_demo.sh does this)")
                return 1
            if word == "logs":
                for line in log_lines(log_dir):
                    c.say(line)
                return 0
            c.say(c.paint("Run statistics (from the vm1 and vm2 logs)", "1"))
            for line in stats_lines(log_dir):
                c.say(line)
            c.say(c.paint("Router counters", "1"))
            code = self.send(Parsed("stats", {"cmd": "stats"}))
            c.say("logs: %s   (`logs` lists every file)" % os.path.abspath(log_dir))
            return code
        if word == "sleep":
            try:
                time.sleep(_num(rest.strip(), "sleep seconds"))
            except UsageError as exc:
                c.say("error: %s" % exc)
                return 1
            return 0
        if word == "pause":
            if sys.stdin.isatty():
                try:
                    input((rest.strip() + " " if rest.strip() else "") + "[press Enter to continue] ")
                except (EOFError, KeyboardInterrupt):
                    pass
            return 0
        if word == "watch":
            try:
                interval = float(_num(rest.strip() or "1", "watch seconds", positive=True))
            except UsageError as exc:
                c.say("error: %s" % exc)
                return 1
            return self.watch(interval)
        try:
            parsed = parse_command(line)
        except UsageError as exc:
            c.say("error: %s" % exc)
            return 1
        return self.send(parsed)

    def print_help(self, topic: str = "") -> None:
        c = self.console
        if topic in BY_NAME:
            c.say("%s\n    %s" % (BY_NAME[topic].usage, BY_NAME[topic].text))
            return
        c.say("Router commands (each is sent as one JSON line and acknowledged):")
        for cmd in COMMANDS:
            c.say("  %-46s %s" % (cmd.usage, cmd.text))
        c.say("Local commands:")
        for usage, text in LOCAL_HELP:
            c.say("  %-46s %s" % (usage, text))

    def watch(self, interval: float) -> int:
        c = self.console
        if self.monitor:
            self.monitor.stats_quiet = True
        prev: Optional[Tuple[float, Dict[str, Any]]] = None
        code = 0
        try:
            while True:
                head = "Chaos Router  %s:%d   %s" % (self.link.host, self.link.port, datetime.now().strftime("%H:%M:%S"))
                try:
                    reply, rtt = self.link.request({"cmd": "stats"})
                    code, held = 0, "?"
                    try:
                        held = str(len(self.link.request({"cmd": "list"})[0].get("packets", [])))
                    except LinkError:
                        pass
                    counters, t = reply.get("stats", {}), time.monotonic()
                    rates = ""
                    if prev and t > prev[0]:
                        rates = "   ".join("%s %.1f/s" % (k, max(v - prev[1].get(k, 0), 0) / (t - prev[0]))
                                           for k, v in counters.items() if isinstance(v, (int, float)))
                    prev = (t, counters)
                    settings = reply.get("settings", {})
                    body = [c.paint("health    UP   (stats reply in %.1f ms)" % rtt, "32"),
                            "mode      %s" % mode_of(settings),
                            "settings  %s" % fmt_settings(settings),
                            "counters  " + "  ".join("%s %s" % kv for kv in counters.items()),
                            "held      %s packet(s)" % held,
                            "rate      %s" % (rates or "(measuring...)")]
                except LinkError as exc:
                    prev, code = None, 2
                    body = [c.paint("health    NOT RESPONDING: %s" % exc, "1;31")]
                with c.lock:
                    sys.stdout.write(("\x1b[2J\x1b[H" if c.tty else "-" * 40 + "\n") + c.paint(head, "1") + "\n"
                                     + "\n".join(body) + "\n(Ctrl-C to stop)\n")
                    sys.stdout.flush()
                time.sleep(interval)
        except KeyboardInterrupt:
            c.say("\nwatch stopped")
        finally:
            if self.monitor:
                self.monitor.stats_quiet = False
        return code

    def run_script(self, path: str, keep_going: bool = False) -> int:
        try:
            with open(path, encoding="utf-8") as handle:
                lines = handle.read().splitlines()
        except OSError as exc:
            self.console.say("cannot read script %s: %s" % (path, exc.strerror or exc))
            return 2
        worst = 0
        for raw in lines:
            line = raw.strip()
            if not line or line.startswith("#"):
                continue
            if line.split(None, 1)[0].lower() not in ("echo", "sleep", "pause"):
                self.console.say(self.console.paint(PROMPT + line, "36"))
            code = self.execute(line)
            worst = max(worst, code)
            # A dead link ends the run even with --keep-going: every later line would fail the same way.
            if self.exit_requested or code == 2 or (code and not keep_going):
                break
        return worst

    def repl(self) -> int:
        c = self.console
        if readline:
            names = sorted([cmd.name for cmd in COMMANDS] + ["help", "send", "json", "status", "watch", "reconnect", "raw", "exit", "results", "logs"])
            readline.set_completer(lambda text, n: ([x for x in names if x.startswith(text)] + [None])[n])
            readline.parse_and_bind("tab: complete")
        while not self.exit_requested:
            c.prompt_active = True
            try:
                line = input(PROMPT)
            except EOFError:
                c.say("")
                break
            except KeyboardInterrupt:
                c.say("")
                continue
            finally:
                c.prompt_active = False
            self.execute(line)
        return 0


# ----------------------------------------------------------------------- main --

def parse_args(argv: Optional[List[str]] = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(
        description="Chaos Router control interface: send live JSON commands, show acknowledgments, "
                    "live stats and router health.",
        epilog="With no command and no --script an interactive shell starts. Type `help` inside it.")
    p.add_argument("--host", default=DEFAULT_HOST, help="router management address, or host:port (default %(default)s)")
    p.add_argument("--port", type=int, default=None, help="router control port (default %d)" % DEFAULT_PORT)
    p.add_argument("--timeout", type=float, default=3.0, help="seconds to wait to connect and per reply (default %(default)s)")
    p.add_argument("--ping-interval", type=float, default=5.0, help="health-check period in seconds, 0 = off (default %(default)s)")
    p.add_argument("--fail-after", type=int, default=2, help="missed pings before the router is flagged DOWN (default %(default)s)")
    p.add_argument("--stats-interval", type=float, default=0.0, help="print a live stats line every N seconds in the shell, 0 = off")
    p.add_argument("--watch", action="store_true", help="refreshing stats dashboard instead of a shell")
    p.add_argument("--interval", type=float, default=1.0, help="dashboard refresh seconds (default %(default)s)")
    p.add_argument("--script", metavar="FILE", help="run commands from a file, then exit")
    p.add_argument("--keep-going", action="store_true", help="with --script, continue after a rejected command")
    p.add_argument("--logs", metavar="DIR", default=os.environ.get("CHAOS_LOGS"),
                   help="folder with this run's client/server/router logs, for `results` and `logs` (default $CHAOS_LOGS)")
    p.add_argument("--raw", action="store_true", help="also print the exact JSON sent and received")
    p.add_argument("--yes", action="store_true", help="do not ask before `quit` stops the router")
    p.add_argument("--no-color", action="store_true")
    p.add_argument("command", nargs=argparse.REMAINDER, help="one command to send, e.g. loss 20")
    args = p.parse_args(argv)
    host, sep, port = args.host.rpartition(":")
    if sep and host and port.isdigit():
        args.host = host
        args.port = int(port) if args.port is None else args.port
    if args.port is None:
        args.port = DEFAULT_PORT
    for name in ("timeout", "interval"):
        if getattr(args, name) <= 0:
            p.error("--%s must be greater than 0" % name)
    return args


def main(argv: Optional[List[str]] = None) -> int:
    args = parse_args(argv)
    console = Console(color=False if args.no_color else None)
    link = RouterLink(args.host, args.port, args.timeout)

    if args.watch:
        try:
            return Session(args, console, link).watch(args.interval)
        finally:
            link.close()
    if args.command or args.script:
        session = Session(args, console, link)
        try:
            if args.script:
                return session.run_script(args.script, args.keep_going)
            return session.execute(" ".join(args.command))
        finally:
            link.close()

    monitor = Monitor(RouterLink(args.host, args.port, args.timeout), console, args.ping_interval,
                      args.stats_interval, args.fail_after, on_recover=link.close)
    session = Session(args, console, link, monitor)
    console.say("Chaos Router control interface  ->  %s:%d" % (args.host, args.port))
    console.say("Type `help` for commands, `results` for run statistics, `watch` for live stats, `exit` to leave (Ctrl-D also works).")
    if args.logs:
        console.say("logs for this run: %s" % os.path.abspath(args.logs))
    try:
        reply, rtt = link.request({"cmd": "ping"})
        monitor.healthy, monitor.last_rtt, monitor.last_mode, monitor.last_ok = True, rtt, reply.get("mode"), time.time()
        console.say(console.paint("connected: router mode=%s (%.1f ms)" % (reply.get("mode"), rtt), "32"))
    except LinkError as exc:
        console.say(console.paint("NOT CONNECTED: %s" % exc, "1;31"))
        console.say("The shell stays open: the health check keeps retrying and each command reconnects.")
    monitor.start()
    try:
        return session.repl()
    finally:
        monitor.stop()
        link.close()


if __name__ == "__main__":
    raise SystemExit(main())
