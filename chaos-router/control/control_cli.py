#!/usr/bin/env python3
"""Chaos Router control interface (todos 1-5).

Sends one JSON command per line over TCP to the router's control port and
prints the router's acknowledgment. Standard library only.

Transport (confirmed): TCP, newline-delimited JSON, one reply line per command.
Router management address 10.0.9.1, port 9003; control machine 10.0.9.4.
The router must be started with --control-host 10.0.9.1.

  python control_cli.py --host 10.0.9.1            interactive shell
  python control_cli.py --host 10.0.9.1 loss 20    one command, then exit
  python control_cli.py --host 10.0.9.1 --watch    live stats dashboard
"""
from __future__ import annotations

import argparse
import json
import math
import socket
import sys
import time
from datetime import datetime
from typing import Any, Dict, Optional, Tuple

DEFAULT_HOST = "10.0.9.1"
DEFAULT_PORT = 9003

HELP = """Commands (each is sent as one JSON line and acknowledged):
  pass                      forward everything untouched, clear all effects
  loss <percent 0-100>      drop each packet with this probability
  delay <ms>                hold each packet, then forward after this delay
  jitter <ms>               add a random extra 0..N ms delay
  drop <n>                  discard the next n packets
  drop <seconds>s           discard all packets for N seconds
  drop #<id>                discard held packet <id>
  reorder <percent 0-100>   hold back this share of packets so later ones overtake them
  reorder_gap <n>           how many later packets pass a held one (default 2)
  corrupt <mode> [percent]  corrupt packets: mode flip | flip-bad (percent default 100)
  corrupt rewrite <old> <new> [percent]   replace text <old> with <new> in packets
  stall <seconds>           hold all packets for N seconds, then release them in order
  bandwidth <kbps>          cap the link speed (0 = no cap); queued packets wait, a full queue drops
  reset                     drop the next TCP segment and RST both ends of the connection
  intercept                hold packets instead of forwarding
  list | show <id>          held packets
  release <id> | release all   forward held packet(s)
  stats                     router counters and current settings
  watch [seconds]           live stats until Ctrl-C
  help | exit"""


class UsageError(ValueError):
    pass


def _num(text: str, label: str, lo: float = 0, hi: Optional[float] = None, positive: bool = False) -> Any:
    try:
        value = float(text)
    except ValueError:
        raise UsageError("%s must be a number, got '%s'" % (label, text))
    if not math.isfinite(value) or value < lo or (hi is not None and value > hi) or (positive and value <= 0):
        raise UsageError("%s is out of range" % label)
    return int(value) if value.is_integer() else value


def _int(text: str, label: str) -> int:
    try:
        value = int(text)
    except ValueError:
        raise UsageError("%s must be a whole number, got '%s'" % (label, text))
    if value < 1:
        raise UsageError("%s must be 1 or more" % label)
    return value


def parse_command(line: str) -> Dict[str, Any]:
    """Turn one typed line into the JSON request the router expects."""
    parts = line.split()
    if not parts:
        raise UsageError("empty command")
    name, args = parts[0].lower(), parts[1:]
    if name in ("pass", "intercept", "list", "stats", "reset"):
        if args:
            raise UsageError("usage: " + name)
        return {"cmd": name}
    if name in ("loss", "delay", "jitter", "reorder", "reorder_gap", "bandwidth"):
        if len(args) != 1:
            raise UsageError("usage: %s <value>" % name)
        if name in ("loss", "reorder"):
            return {"cmd": name, "value": _num(args[0], name + " percent", 0, 100)}
        if name == "reorder_gap":
            return {"cmd": name, "value": _int(args[0], "reorder gap")}
        if name == "bandwidth":
            return {"cmd": name, "value": _num(args[0], "bandwidth kbps", 0)}
        return {"cmd": name, "value": _num(args[0], name + " ms", 0)}
    if name == "stall":
        if len(args) != 1:
            raise UsageError("usage: stall <seconds>")
        return {"cmd": "stall", "value": _num(args[0].rstrip("s"), "stall seconds", positive=True)}
    if name == "corrupt":
        usage = "usage: corrupt flip|flip-bad [percent] | corrupt rewrite <old> <new> [percent]"
        if not args:
            raise UsageError(usage)
        mode = args[0].lower()
        if mode in ("flip", "flip-bad"):
            if len(args) > 2:
                raise UsageError(usage)
            request = {"cmd": "corrupt", "mode": mode}
            rest = args[1:]
        elif mode == "rewrite":
            if len(args) not in (3, 4):
                raise UsageError(usage)
            request = {"cmd": "corrupt", "mode": mode, "old": args[1], "new": args[2]}
            rest = args[3:]
        else:
            raise UsageError(usage)
        request["value"] = _num(rest[0], "corrupt percent", 0, 100) if rest else 100
        return request
    if name == "drop":
        if len(args) != 1:
            raise UsageError("usage: drop <n> | drop <seconds>s | drop #<id>")
        word = args[0]
        if word.startswith("#"):
            return {"cmd": "drop", "id": _int(word[1:], "packet id")}
        if word.endswith("s"):
            return {"cmd": "drop", "value": "%gs" % _num(word[:-1], "drop seconds", positive=True)}
        return {"cmd": "drop", "value": _int(word, "drop count")}
    if name in ("show", "release"):
        if len(args) != 1:
            raise UsageError("usage: %s <id>" % name)
        if name == "release" and args[0].lower() == "all":
            return {"cmd": "release", "id": "all"}
        return {"cmd": name, "id": _int(args[0].lstrip("#"), "packet id")}
    raise UsageError("unknown command '%s'. Type help" % parts[0])


class RouterLink:
    """TCP connection to the router: send one line, read one reply line."""

    def __init__(self, host: str, port: int, timeout: float = 3.0) -> None:
        self.host, self.port, self.timeout = host, port, timeout
        self.sock: Optional[socket.socket] = None
        self.rfile: Any = None

    def close(self) -> None:
        for obj in (self.rfile, self.sock):
            if obj is not None:
                try:
                    obj.close()
                except OSError:
                    pass
        self.sock = self.rfile = None

    def request(self, payload: Dict[str, Any]) -> Tuple[Dict[str, Any], float]:
        """Send one command; return (reply, round-trip ms). Raises ConnectionError."""
        try:
            if self.sock is None:
                self.sock = socket.create_connection((self.host, self.port), timeout=self.timeout)
                self.sock.settimeout(self.timeout)
                self.rfile = self.sock.makefile("rb")
            start = time.perf_counter()
            self.sock.sendall((json.dumps(payload) + "\n").encode())
            line = self.rfile.readline()
            if not line:
                raise ConnectionError("router closed the connection")
            return json.loads(line), (time.perf_counter() - start) * 1000
        except (OSError, ValueError) as exc:
            self.close()
            raise ConnectionError("cannot reach router at %s:%d (%s)" % (self.host, self.port, exc))


def fmt_settings(s: Dict[str, Any]) -> str:
    return "loss %g%%   delay %g ms   jitter %g ms" % (
        float(s.get("loss", 0)) * 100, float(s.get("delay_ms", 0)), float(s.get("jitter_ms", 0)))


def show_reply(request: Dict[str, Any], reply: Dict[str, Any], rtt: float) -> int:
    stamp = datetime.now().strftime("%H:%M:%S.%f")[:-3]
    sent = " ".join([request["cmd"]] + [str(v) for k, v in request.items() if k != "cmd"])
    if not reply.get("ok"):
        print("[%s] REJECTED  %s -> router says: %s" % (stamp, sent, reply.get("error", reply)))
        return 1
    extra = "mode=%s" % reply["mode"] if "mode" in reply else ""
    print("[%s] ACK  %s   %s   (%.1f ms)" % (stamp, sent, extra, rtt))
    if request["cmd"] == "stats":
        print("    counters  " + "  ".join("%s %s" % kv for kv in reply.get("stats", {}).items()))
        print("    settings  " + fmt_settings(reply.get("settings", {})))
    elif request["cmd"] in ("list", "show"):
        packets = reply.get("packets") or [reply.get("packet", {})]
        for p in packets:
            print("    #%s %s %s:%s -> %s:%s len=%s" % (p.get("id"), p.get("protocol"), p.get("src"),
                  p.get("src_port"), p.get("dst"), p.get("dst_port"), p.get("length")))
        if not packets[0]:
            print("    (none)")
    return 0


def watch(link: RouterLink, interval: float) -> int:
    prev: Optional[Tuple[float, Dict[str, int]]] = None
    try:
        while True:
            try:
                reply, _ = link.request({"cmd": "stats"})
            except ConnectionError as exc:
                print("\x1b[2J\x1b[H" + str(exc))
                time.sleep(interval)
                continue
            counters, now = reply.get("stats", {}), time.monotonic()
            rate = ""
            if prev and now > prev[0]:
                rate = "   rate  seen %.1f/s  dropped %.1f/s" % tuple(
                    max(counters.get(k, 0) - prev[1].get(k, 0), 0) / (now - prev[0]) for k in ("seen", "dropped"))
            prev = (now, counters)
            print("\x1b[2J\x1b[HChaos Router %s:%d   %s" % (link.host, link.port, datetime.now().strftime("%H:%M:%S")))
            print("settings  " + fmt_settings(reply.get("settings", {})))
            print("counters  " + "  ".join("%s %s" % kv for kv in counters.items()) + rate)
            print("(Ctrl-C to stop)")
            time.sleep(interval)
    except KeyboardInterrupt:
        print()
        return 0


def run_line(link: RouterLink, line: str) -> int:
    try:
        request = parse_command(line)
    except UsageError as exc:
        print("error: %s" % exc)
        return 1
    try:
        reply, rtt = link.request(request)
    except ConnectionError as exc:
        print("ERROR: %s" % exc)
        return 2
    return show_reply(request, reply, rtt)


def main(argv: Optional[list] = None) -> int:
    p = argparse.ArgumentParser(description="Chaos Router control interface")
    p.add_argument("--host", default=DEFAULT_HOST, help="router management address (default %(default)s)")
    p.add_argument("--port", type=int, default=DEFAULT_PORT)
    p.add_argument("--timeout", type=float, default=3.0)
    p.add_argument("--watch", action="store_true", help="live stats dashboard")
    p.add_argument("--interval", type=float, default=1.0, help="refresh seconds for --watch")
    p.add_argument("command", nargs=argparse.REMAINDER, help="one command to send, e.g. loss 20")
    args = p.parse_args(argv)
    link = RouterLink(args.host, args.port, args.timeout)
    try:
        if args.watch:
            return watch(link, args.interval)
        if args.command:
            return run_line(link, " ".join(args.command))
        print("Chaos Router control -> %s:%d   (help for commands, exit to leave)" % (args.host, args.port))
        while True:
            try:
                line = input("chaos> ").strip()
            except (EOFError, KeyboardInterrupt):
                print()
                return 0
            word = line.split()[0].lower() if line else ""
            if word in ("exit", "quit"):
                return 0
            if word in ("help", "?"):
                print(HELP)
            elif word == "watch":
                watch(link, float(line.split()[1]) if len(line.split()) > 1 else 1.0)
            elif line:
                run_line(link, line)
    finally:
        link.close()


if __name__ == "__main__":
    raise SystemExit(main())
