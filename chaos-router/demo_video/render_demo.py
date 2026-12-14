#!/usr/bin/env python3
"""Render a recording from record_demo.sh into an MP4.

    python demo_video/render_demo.py [RECORDING_DIR] [OUTPUT.mp4]

Every frame shows exactly what each program had written at that moment of the
live run (record_demo.sh logs every file's size 5 times a second). Nothing is
re-enacted: the panels are the real output of the control CLI, both clients,
the router log and the server.
"""
from __future__ import annotations

import csv
import json
import re
import shutil
import subprocess
import sys
import tempfile
from datetime import datetime
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

HERE = Path(__file__).resolve().parent
W, H = 1920, 1080
FPS_IN, FPS_OUT = 5, 30
CARD_SECONDS = 5

FONT_DIR = Path("/usr/share/fonts/google-noto")
MONO = ImageFont.truetype(str(FONT_DIR / "NotoSansMono-Regular.ttf"), 16)
MONO_BOLD = ImageFont.truetype(str(FONT_DIR / "NotoSansMono-Bold.ttf"), 16)
HEAD = ImageFont.truetype(str(FONT_DIR / "NotoSansMono-Bold.ttf"), 18)
TITLE = ImageFont.truetype(str(FONT_DIR / "NotoSansMono-Bold.ttf"), 38)
TEXT = ImageFont.truetype(str(FONT_DIR / "NotoSansMono-Regular.ttf"), 23)
BIG = ImageFont.truetype(str(FONT_DIR / "NotoSansMono-Bold.ttf"), 64)

BG, PANEL, EDGE = (16, 18, 22), (24, 27, 33), (52, 57, 66)
FG, DIM = (214, 218, 224), (128, 134, 144)
GREEN, RED, AMBER, CYAN, MAGENTA, YELLOW, PINK = (
	(98, 201, 120), (239, 96, 96), (240, 170, 70), (95, 190, 235), (200, 130, 235), (240, 215, 95), (245, 140, 190))

CHAR_W = MONO.getlength("M")
LINE_H = 20

# One line of narration per step, keyed by the step number in the "=== N." header.
NARRATION = {
	"start": "vm1 streams 5 UDP and 5 TCP messages per second through the router. vm2 checks each SHA-256 and reports GOOD / BAD over the management network.",
	"1": "No effects: every message on both protocols is reported GOOD.",
	"2": "Five UDP packets are dropped. UDP never retransmits, so vm1 prints NO REPORT for five sequence numbers.",
	"3": "Every UDP message now arrives 2 s late; jitter adds 0-500 ms more, so arrivals spread out and can overtake each other.",
	"4": "Held UDP packets do not reach vm2 until released. Packet #1 is inspected, its payload replaced, then released: vm2 reports it BAD.",
	"5": "Three TCP segments are dropped. TCP retransmits them (RETX in the router log), so every TCP message is still GOOD.",
	"6": "TCP segments are held for 3 s: the stream stalls, then recovers with nothing lost once they are released.",
	"7a": "UDP flip: bits change and the checksum is recomputed, so vm2's app gets wrong data (BAD). flip-bad: the OS discards it (NO REPORT).",
	"7b": "TCP flip: the checksum is valid, so wrong data reaches the app (BAD). flip-bad: the OS discards it and TCP retransmits: still GOOD.",
	"8": "UDP loses data silently; TCP retransmits and recovers. A checksum catches random damage, not a deliberate edit with a valid checksum.",
	"9": "reset drops the next TCP segment and sends an RST to both ends: vm1 and vm2 both see 'Connection reset by peer'.",
}

# Panel: (key, title, x, y, w, h)
TOP = 132
LEFT_W = 770
COL_W = (W - LEFT_W - 40) // 2
HALF = (H - TOP - 30) // 2
PANELS = [
	("control.out", "Control interface   control/control_cli.py  ->  router :9003", 10, TOP, LEFT_W, H - TOP - 10),
	("udp.out", "vm1  UDP client reports   (data to :5000)", LEFT_W + 20, TOP, COL_W, HALF),
	("tcp.out", "vm1  TCP client reports   (data to :5001)", LEFT_W + 20, TOP + HALF + 10, COL_W, HALF),
	("router.jsonl", "Router   one line per packet decision", LEFT_W + 30 + COL_W, TOP, COL_W, HALF),
	("server.out", "vm2  server   hash check per message", LEFT_W + 30 + COL_W, TOP + HALF + 10, COL_W, HALF),
]


def color_for(line: str) -> tuple[tuple[int, int, int], bool]:
	"""Text colour (and bold) for one panel line."""
	s = line.lstrip()
	if s.startswith("==="):
		return YELLOW, True
	if s.startswith("chaos>"):
		return FG, True
	if "REJECTED" in s or "LINK ERROR" in s or "reset by peer" in s or " RESET" in s or s.startswith("data connection error"):
		return RED, True
	if "[late]" in s:
		return AMBER, False
	if s.startswith("NO REPORT"):
		return AMBER, True
	if s.startswith("BAD") or " BAD " in s[:12]:
		return RED, True
	if s.startswith("end of run"):
		return YELLOW, True
	if s.startswith("GOOD"):
		return GREEN, False
	if "ACK" in s[:30]:
		return CYAN, False
	if "dropped" in s[:24] or "reset" in s[:24]:
		return RED, False
	if "RETX" in s:
		return PINK, True
	if "flip" in s or "edited" in s[:24] or "intercepted" in s[:24]:
		return MAGENTA, False
	if "delayed" in s[:24]:
		return AMBER, False
	if s.startswith("#") or s.startswith("text:") or s.startswith("hex:") or s.startswith("counters") or s.startswith("settings"):
		return DIM, False
	return FG, False


class RouterView:
	"""Turns router.jsonl lines into short, readable decision lines."""

	def __init__(self) -> None:
		self.seen_tcp: set[int] = set()
		self.lines: list[str] = []
		self.consumed = 0

	def advance(self, raw_lines: list[str]) -> list[str]:
		for raw in raw_lines[self.consumed:]:
			self.consumed += 1
			try:
				r = json.loads(raw)
			except ValueError:
				continue
			when = datetime.fromisoformat(r["time"]).astimezone().strftime("%H:%M:%S.%f")[:-3]
			proto = r.get("proto", "?")
			seqs = r.get("seqs") or []
			what = "seq=" + ",".join(map(str, seqs)) if seqs else (f"{proto} {r.get('flags', '')}".strip() if proto == "tcp" else "")
			marks = []
			if proto == "tcp" and r.get("payload_len", 0) > 0 and "tcp_seq" in r:
				if r["tcp_seq"] in self.seen_tcp:
					marks.append("RETX")
				self.seen_tcp.add(r["tcp_seq"])
			if r.get("corrupt"):
				marks.append(r["corrupt"])
			if r.get("delay_ms") is not None and r["action"] == "delayed":
				marks.append(f"{r['delay_ms']:.0f} ms")
			if r.get("rst_sent"):
				marks.append(f"RST x{r['rst_sent']}")
			# A delayed packet is logged again when released; show only the decision.
			if r["action"] == "passed" and r.get("delay_ms") is not None:
				continue
			self.lines.append(f"{when}  {r['action']:<11} {proto:<4} {what:<12} {' '.join(marks)}".rstrip())
		return self.lines


def client_lines(text: str) -> list[str]:
	"""Client output, with its closing multi-line JSON summary folded into one line."""
	lines = text.splitlines()
	if "{" not in lines:
		return lines
	cut = lines.index("{")
	try:
		summary = json.loads("\n".join(lines[cut:]))["client"]
		tail = [f"end of run: GOOD {summary['GOOD']}  BAD {summary['BAD']}  NO REPORT {summary['NO REPORT']}"]
	except (ValueError, KeyError, TypeError):
		tail = []  # still being written
	return lines[:cut] + tail


def server_lines(text: str) -> list[str]:
	out = []
	for line in text.splitlines():
		if line.startswith("{"):
			try:
				r = json.loads(line)
			except ValueError:
				continue
			event = r.get("event", "")
			if event == "tcp_open":
				out.append("tcp connection opened")
			elif event == "tcp_close":
				out.append("tcp connection closed")
			elif event.startswith("tcp_error"):
				out.append("tcp connection RESET: " + event.split(":", 1)[-1].strip())
			continue
		out.append(line)
	return out


def fit(line: str, width: int) -> str:
	limit = int((width - 24) // CHAR_W)
	return line if len(line) <= limit else line[: limit - 1] + "…"


def draw_panel(d: ImageDraw.ImageDraw, title: str, x: int, y: int, w: int, h: int, lines: list[str]) -> None:
	d.rounded_rectangle([x, y, x + w, y + h], radius=10, fill=PANEL, outline=EDGE, width=2)
	d.text((x + 14, y + 9), title, font=HEAD, fill=FG)
	d.line([x + 2, y + 38, x + w - 2, y + 38], fill=EDGE, width=2)
	rows = (h - 52) // LINE_H
	for i, line in enumerate(lines[-rows:]):
		colour, bold = color_for(line)
		d.text((x + 12, y + 46 + i * LINE_H), fit(line, w), font=MONO_BOLD if bold else MONO, fill=colour)


def wrap(text: str, font: ImageFont.FreeTypeFont, width: int) -> list[str]:
	words, lines, cur = text.split(), [], ""
	for word in words:
		trial = f"{cur} {word}".strip()
		if font.getlength(trial) <= width:
			cur = trial
		else:
			lines.append(cur)
			cur = word
	return lines + [cur] if cur else lines


def card(lines: list[tuple[str, ImageFont.FreeTypeFont, tuple[int, int, int]]]) -> Image.Image:
	img = Image.new("RGB", (W, H), BG)
	d = ImageDraw.Draw(img)
	heights = [font.size + 22 for _, font, _ in lines]
	y = (H - sum(heights)) // 2
	for (text, font, colour), step in zip(lines, heights):
		d.text(((W - font.getlength(text)) // 2, y), text, font=font, fill=colour)
		y += step
	return img


# Results section: graphs from real sweeps made by scripts/run_experiments.sh.
# The text on each slide is computed from that sweep's summary.csv.
RESULTS_DIR = HERE.parent / "results"
SWEEPS = ["20261213-195907-loss", "20261213-203004-loss"]
RESULT_SECONDS = 10


def loss_of(row: dict[str, str]) -> float:
	return float(row["label"].split("=", 1)[1])


def udp_tcp_points(rows: list[dict[str, str]]) -> tuple[str, list[str]]:
	top = max(loss_of(r) for r in rows)
	at = {(r["proto"], loss_of(r)): r for r in rows}
	udp, tcp, tcp0 = at[("udp", top)], at[("tcp", top)], at[("tcp", 0.0)]
	return "Result 1: UDP vs TCP as the router drops more packets", [
		f"{len(rows) // 2} loss settings, {udp['sent']} messages per run, one UDP and one TCP run each.",
		f"At {top:g}% loss UDP lost {float(udp['loss_pct']):g}% of its messages; TCP lost {float(tcp['loss_pct']):g}%.",
		f"TCP paid in time instead: mean delay {float(tcp0['delay_mean_ms']):.1f} ms at 0% loss, "
		f"{float(tcp['delay_mean_ms']):.0f} ms at {top:g}%, after {tcp['tcp_retransmitted_segments']} retransmitted segments.",
	]


def cc_points(rows: list[dict[str, str]]) -> tuple[str, list[str]]:
	top = max(loss_of(r) for r in rows)
	worst = sorted((r for r in rows if loss_of(r) == top), key=lambda r: -float(r["goodput_mbps"]))
	clean = {r["cc"]: r for r in rows if loss_of(r) == 0}
	delivered = all(r["received_intact"] == r["sent"] for r in rows)
	names = ", ".join(r["cc"] for r in worst)
	return "Result 2: TCP congestion control (cubic, reno, bbr) under loss", [
		f"One bulk transfer of {rows[0]['sent']} messages per setting through a rate-limited link; "
		+ ("every message arrived intact in every run." if delivered else "some runs lost messages."),
		f"At {top:g}% loss, goodput (Mbit/s): " + ",  ".join(f"{r['cc']} {float(r['goodput_mbps']):.2f}" for r in worst)
		+ f"   (all about {float(clean[worst[0]['cc']]['goodput_mbps']):.1f} at 0%).",
		f"Loss-based cubic and reno cut their rate when packets vanish; bbr models the link and keeps sending, "
		f"but queues more: mean delay {float(clean['bbr']['delay_mean_ms']) / 1000:.1f} s vs "
		f"{float(clean['cubic']['delay_mean_ms']) / 1000:.1f} s for cubic with no loss.",
	]


def result_slides() -> list[Image.Image]:
	slides = []
	for name in SWEEPS:
		folder = RESULTS_DIR / name
		if not (folder / "summary.csv").exists() or not (folder / "sweep_loss.png").exists():
			print(f"skipping results slide: {folder} not found")
			continue
		rows = list(csv.DictReader((folder / "summary.csv").open()))
		title, points = (cc_points if rows[0].get("cc") else udp_tcp_points)(rows)
		img = Image.new("RGB", (W, H), BG)
		d = ImageDraw.Draw(img)
		d.text((40, 30), title, font=TITLE, fill=YELLOW)
		d.text((42, 84), f"Measured with scripts/run_experiments.sh   (results/{name})", font=TEXT, fill=DIM)
		graph = Image.open(folder / "sweep_loss.png").convert("RGB")
		gw = W - 80
		graph = graph.resize((gw, round(graph.height * gw / graph.width)), Image.LANCZOS)
		panel = Image.new("RGB", (gw + 20, graph.height + 20), (255, 255, 255))
		panel.paste(graph, (10, 10))
		img.paste(panel, (30, 140))
		y = 140 + panel.height + 40
		for point in points:
			for i, line in enumerate(wrap(point, TEXT, W - 140)):
				indent = 44 + (TEXT.getlength("•  ") if i else 0)
				d.text((indent, y), ("" if i else "•  ") + line, font=TEXT, fill=FG)
				y += 34
			y += 10
		slides.append(img)
	return slides


def main() -> int:
	rec = Path(sys.argv[1]) if len(sys.argv) > 1 else HERE / "recording"
	out = Path(sys.argv[2]) if len(sys.argv) > 2 else HERE / "chaos_router_demo.mp4"
	frames = [json.loads(line) for line in (rec / "frames.jsonl").read_text().splitlines() if line.strip()]
	data = {key: (rec / key).read_bytes() if (rec / key).exists() else b"" for key, *_ in PANELS}
	# Start once both clients are streaming; stop a few seconds after the control script ends.
	first = next(i for i, f in enumerate(frames) if f["sizes"]["udp.out"] and f["sizes"]["tcp.out"])
	control_final = len(data["control.out"])
	last = next((i for i, f in enumerate(frames) if f["sizes"]["control.out"] >= control_final and control_final), len(frames) - 1)
	frames = frames[max(0, first - 3): min(len(frames), last + 4 * FPS_IN)]

	out.parent.mkdir(parents=True, exist_ok=True)
	tmp = Path(tempfile.mkdtemp(prefix=".demo-frames-", dir=out.parent))
	n = 0

	def emit(img: Image.Image, copies: int = 1) -> None:
		nonlocal n
		for i in range(copies):
			n += 1
			if i == 0:
				img.save(tmp / f"f{n:05d}.png")
			else:  # a held slide: repeat the frame just saved
				shutil.copyfile(tmp / f"f{n - 1:05d}.png", tmp / f"f{n:05d}.png")

	intro = card([
		("Chaos Router", BIG, FG),
		("live demo, recorded from a real run", TEXT, DIM),
		("", TEXT, FG),
		("vm1 client 10.0.1.2  ->  router (NFQUEUE)  ->  vm2 server 10.0.2.2", TEXT, CYAN),
		("good/bad reports: vm2 -> vm1 over the management network 10.0.9.0/24", TEXT, DIM),
		("", TEXT, FG),
		("Commands are sent live from the control interface; each one is acknowledged.", TEXT, FG),
	])
	emit(intro, CARD_SECONDS * FPS_IN)

	router = RouterView()
	start_wall = frames[0]["wall"]
	for f in frames:
		img = Image.new("RGB", (W, H), BG)
		d = ImageDraw.Draw(img)
		views = {key: data[key][: f["sizes"][key]].decode("utf-8", "replace") for key in data}
		control = views["control.out"].splitlines()
		headers = [line for line in control if line.startswith("=== ")]
		if headers:
			title = headers[-1].strip("= ").strip()
			step = re.match(r"(\d+[a-z]?)\.", title)
			narration = NARRATION.get(step.group(1) if step else "", "")
		else:
			title, narration = "Starting: router, vm2 server and both vm1 clients", NARRATION["start"]
		d.text((24, 14), title, font=TITLE, fill=YELLOW)
		for i, line in enumerate(wrap(narration, TEXT, W - 300)[:2]):
			d.text((26, 66 + i * 28), line, font=TEXT, fill=FG)
		clock = f"t = {f['wall'] - start_wall:5.1f} s"
		d.text((W - 24 - TEXT.getlength(clock), 22), clock, font=TEXT, fill=DIM)
		d.text((W - 24 - TEXT.getlength("LIVE RUN"), 56), "LIVE RUN", font=TEXT, fill=RED)

		router_lines = router.advance(views["router.jsonl"].splitlines())
		content = {
			"control.out": control,
			"udp.out": client_lines(views["udp.out"]),
			"tcp.out": client_lines(views["tcp.out"]),
			"router.jsonl": router_lines,
			"server.out": server_lines(views["server.out"]),
		}
		for key, title_text, x, y, w, h in PANELS:
			draw_panel(d, title_text, x, y, w, h, content[key])
		emit(img)

	for slide in result_slides():
		emit(slide, RESULT_SECONDS * FPS_IN)

	outro = card([
		("Chaos Router", BIG, FG),
		("UDP loses data silently.  TCP retransmits and recovers.", TEXT, FG),
		("", TEXT, FG),
		("Every panel was the real output of the router, apps and control interface,", TEXT, DIM),
		("recorded in Linux network namespaces (demo_video/record_demo.sh).", TEXT, DIM),
	])
	emit(outro, CARD_SECONDS * FPS_IN)

	# H.264 in MP4 plays everywhere (browsers, PowerPoint). Fedora's ffmpeg has
	# OpenH264 rather than x264, so use whichever is present.
	encoders = subprocess.run(["ffmpeg", "-hide_banner", "-encoders"], capture_output=True, text=True).stdout
	codec = ["-c:v", "libx264", "-crf", "20"] if " libx264 " in encoders else ["-c:v", "libopenh264", "-b:v", "6M"]
	subprocess.run([
		"ffmpeg", "-y", "-loglevel", "error", "-framerate", str(FPS_IN), "-i", str(tmp / "f%05d.png"),
		"-r", str(FPS_OUT), *codec, "-pix_fmt", "yuv420p", "-movflags", "+faststart", str(out),
	], check=True)
	shutil.rmtree(tmp)
	print(f"wrote {out} ({n / FPS_IN:.0f} s)")
	return 0


if __name__ == "__main__":
	raise SystemExit(main())
