#!/usr/bin/env python3
"""Join the client, router and server logs by (run, seq); compute loss, delay,
jitter and reordering; check the three views agree; draw UDP versus TCP graphs.

    python analysis/compare.py --client logs/client.jsonl --server logs/server.jsonl \
        --router logs/router.jsonl --out results/

Writes results/summary.csv (one row per run), results/messages.csv (one row per
message), results/mismatches.csv (three-way disagreements) and PNG graphs.

Metric definitions:
  loss        sent but never received intact (RFC 7680 style, per run)
  delay       server recv_at - client sent_at, first intact copy (RFC 7679).
              Only meaningful when client and server share a clock (namespaces).
  jitter      mean |delay[i] - delay[i-1]| over consecutive received seqs (IPDV, RFC 3393)
  reordered   arrivals with a seq lower than one already received (RFC 4737)
Label runs with the client's --label, e.g. "loss=10", "delay=200", to get sweep graphs.
"""
from __future__ import annotations

import argparse
import csv
import json
import re
import statistics
from collections import defaultdict
from datetime import datetime
from pathlib import Path
from typing import Any

# Validated categorical slots 1-4, assigned in fixed order. TCP runs that name a
# congestion control algorithm get their own series instead of plain "tcp".
COLORS = {"udp": "#257de0", "tcp": "#f47230", "cubic": "#f47230", "reno": "#00b894", "bbr": "#f2a600"}
SERIES_ORDER = ("udp", "tcp", "cubic", "reno", "bbr")
SERIES_NAME = {"udp": "UDP", "tcp": "TCP", "cubic": "TCP CUBIC", "reno": "TCP Reno", "bbr": "TCP BBR"}
EXTRA_COLORS = ("#ee7fac", "#7a6ff0", "#8c6d46")  # slots 5+ for any other algorithm


def series_of(proto: Any, cc: Any) -> str:
    return str(cc) if proto == "tcp" and cc else str(proto)


def ordered_series(names: Any) -> list[str]:
    names = set(names)
    return [n for n in SERIES_ORDER if n in names] + sorted(names - set(SERIES_ORDER))


def color_of(series: str) -> str:
    if series in COLORS:
        return COLORS[series]
    extras = sorted(k for k in COLORS if k not in SERIES_ORDER)
    COLORS[series] = EXTRA_COLORS[len(extras) % len(EXTRA_COLORS)]
    return COLORS[series]
INK, INK2, GRID = "#1f1f1f", "#6b6b6b", "#e6e6e6"
# Seconds after a run's last send during which a stray server copy still counts as that run's
# (covers in-flight, delayed and stalled packets; the client waits 3 s for reports by default).
RUN_MARGIN_S = 5.0
# A message's send time, as the server's "raw" field quotes it. The client
# writes sent_at as a float with this many digits, and it is unique per message.
SENT_AT_RE = re.compile(r'"sent_at"\s*:\s*(\d{9,}\.\d+)|(\d{10}\.\d{3,})')


def read_jsonl(paths: list[str]) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for path in paths:
        for line in Path(path).read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line:
                try:
                    rows.append(json.loads(line))
                except ValueError:
                    print(f"warning: skipped bad line in {path}")
    return rows


def epoch(value: Any) -> float | None:
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        try:
            return datetime.fromisoformat(value).timestamp()
        except ValueError:
            return None
    return None


def pct(n: float, d: float) -> float | None:
    return round(100 * n / d, 2) if d else None


def analyse(client: list[dict], server: list[dict], router: list[dict]) -> tuple[list[dict], list[dict], list[dict]]:
    runs: dict[str, dict[str, Any]] = {}
    sent: dict[tuple[str, int], float] = {}
    by_sent_at: dict[float, tuple[str, int]] = {}
    sent_bytes: dict[tuple[str, int], int] = {}
    verdict: dict[tuple[str, int], str] = {}
    for r in client:
        run = r.get("run")
        if run is None:
            continue
        info = runs.setdefault(run, {"run": run, "proto": r.get("proto"), "label": r.get("label", ""), "cc": r.get("cc")})
        ev, seq = r.get("event"), r.get("seq")
        if ev == "start":
            info["start"] = r.get("at")
            info["rate"] = r.get("rate")
            if r.get("cc_in_use"):
                info["cc"] = r["cc_in_use"]  # what the kernel actually used
        elif ev == "sent":
            sent[(run, seq)] = r["sent_at"]
            by_sent_at[float(r["sent_at"])] = (run, seq)
            if isinstance(r.get("bytes"), int):
                sent_bytes[(run, seq)] = r["bytes"]
        elif ev in ("report", "no_report") and (run, seq) not in verdict:
            verdict[(run, seq)] = r.get("verdict") if ev == "report" else "NO REPORT"

    # Time window of each run, per protocol: first send to last send plus a margin
    # for late arrivals. Runs are sequential, so a timestamp falls in at most one.
    windows: dict[str, list[tuple[float, float, str]]] = defaultdict(list)
    for run, info in runs.items():
        times = [t for (rn, _), t in sent.items() if rn == run]
        if times:
            windows[info["proto"]].append((min(times), max(times) + RUN_MARGIN_S, run))

    def run_at(proto: Any, when: Any) -> str | None:
        when = epoch(when)
        if when is None:
            return None
        matches = [(start, run) for start, end, run in windows.get(proto, []) if start <= when <= end]
        return max(matches)[1] if matches else None

    def identify(r: dict) -> tuple[str, int] | None:
        """(run, seq) of a damaged copy, read from the send time in its raw text.

        Corruption can hit the "seq" or "run" text itself, so the server logs no
        seq or a wrong one. The send time is unique per message, so if it
        survived it names the message exactly.
        """
        for match in SENT_AT_RE.finditer(r.get("raw") or ""):
            key = by_sent_at.get(float(match.group(1) or match.group(2)))
            if key is not None:
                return key
        return None

    arrivals: dict[str, list[tuple[float, int]]] = defaultdict(list)   # run -> (recv_at, seq) intact
    first_good: dict[tuple[str, int], float] = {}
    bad_seen: dict[tuple[str, int], int] = defaultdict(int)
    copies: dict[tuple[str, int], int] = defaultdict(int)
    reattributed = 0
    garbled_copies: dict[tuple[str, int], int] = defaultdict(int)  # copies that arrived with a bad run id or seq
    identified = 0
    for r in server:
        if r.get("event") != "recv":
            continue
        if not r.get("hash_ok"):
            key = identify(r)
            if key is not None:
                if key != (r.get("run"), r.get("seq")):
                    # The server's report quoted the damaged run/seq, so the
                    # client could not match it to this message.
                    identified += 1
                    garbled_copies[key] += 1
                r = {**r, "run": key[0], "seq": key[1]}
        if r.get("seq") is None:
            continue
        run = r.get("run")
        if run not in runs and not r.get("hash_ok"):
            # Corruption can hit the message's own "run" field, leaving it missing
            # or garbled in the server log. Assign the copy to the run of the same
            # protocol that was in progress when it arrived.
            run = run_at(r.get("proto"), r.get("recv_at"))
            if run is not None:
                reattributed += 1
                garbled_copies[(run, r["seq"])] += 1
        if run is None:
            continue
        r = {**r, "run": run}
        key = (run, r["seq"])
        copies[key] += 1
        if r.get("hash_ok"):
            arrivals[r["run"]].append((r["recv_at"], r["seq"]))
            first_good.setdefault(key, r["recv_at"])
        else:
            bad_seen[key] += 1
    if identified:
        print(f"note: {identified} corrupted server copies had a damaged run or seq; "
              "identified them by their send time")
    if reattributed:
        print(f"note: {reattributed} corrupted server copies had a missing or garbled run id; "
              "assigned to the run in progress when they arrived")

    actions: dict[tuple[str, int], list[str]] = defaultdict(list)
    router_delay: dict[tuple[str, int], float] = {}
    # Packet-level counts per run. One TCP segment can carry several messages,
    # so per-message counts would overstate drops and retransmits.
    pkt_seen: dict[str, int] = defaultdict(int)
    pkt_dropped: dict[str, int] = defaultdict(int)
    tcp_seen_seq: dict[str, set] = defaultdict(set)
    tcp_retx: dict[str, int] = defaultdict(int)
    for r in router:
        run = r.get("run")
        if run and not (r.get("action") == "passed" and r.get("delay_ms") is not None):
            pkt_seen[run] += 1
            if r.get("action") == "dropped":
                pkt_dropped[run] += 1
            if r.get("proto") == "tcp" and r.get("payload_len", 0) > 0 and "tcp_seq" in r:
                if r["tcp_seq"] in tcp_seen_seq[run]:
                    tcp_retx[run] += 1
                tcp_seen_seq[run].add(r["tcp_seq"])
        # A delayed packet is logged twice: "delayed" on arrival, then "passed"
        # (with delay_ms) on release. Count only the arrival decision.
        if r.get("action") == "passed" and r.get("delay_ms") is not None:
            continue
        for seq in r.get("seqs", []) if run else []:
            actions[(run, seq)].append(r.get("action", "?"))
            if r.get("action") == "delayed" and r.get("delay_ms") is not None:
                router_delay.setdefault((run, seq), r["delay_ms"])
    # Router checks only apply to runs the router actually logged (a baseline
    # run without the router, or traffic outside the NFQUEUE rule, has none).
    router_runs = {run for run, _ in actions}

    messages, summaries, mismatches = [], [], []
    split_notes: list[dict] = []
    for run, info in runs.items():
        seqs = sorted(s for (rn, s) in sent if rn == run)
        delays: list[float] = []
        for seq in seqs:
            key = (run, seq)
            d = (first_good[key] - sent[key]) * 1000 if key in first_good else None
            acts = actions.get(key, [])
            row = {
                "run": run, "proto": info["proto"], "series": series_of(info["proto"], info.get("cc")),
                "label": info["label"], "seq": seq,
                "sent_at": sent[key], "recv_at": first_good.get(key), "delay_ms": round(d, 3) if d is not None else None,
                "copies_received": copies.get(key, 0), "bad_copies": bad_seen.get(key, 0),
                "client_verdict": verdict.get(key), "router_actions": "|".join(acts),
                "router_delay_ms": router_delay.get(key),
            }
            messages.append(row)
            if d is not None:
                delays.append(d)

            # ---- three-way checks ----
            def flag(problem: str) -> None:
                mismatches.append({"run": run, "proto": info["proto"], "seq": seq, "problem": problem,
                                   "router_actions": row["router_actions"], "client_verdict": row["client_verdict"],
                                   "copies_received": row["copies_received"]})
            delivered = copies.get(key, 0) > 0
            if run in router_runs:
                if not acts and delivered and info["proto"] == "tcp":
                    # A message cut by a segment boundary (common in coalesced
                    # retransmits) has no complete "seq" in either segment, so the
                    # router log can't name it. A measurement limit, not a bug.
                    split_notes.append({"run": run, "seq": seq})
                elif not acts and delivered:
                    flag("server received a message the router never logged")
                elif acts and all(a == "dropped" for a in acts) and delivered:
                    flag("router dropped every copy but server received it")
                elif info["proto"] == "udp" and any(a != "dropped" for a in acts) and not delivered:
                    flag("router forwarded it but server never received it")
            cv = verdict.get(key)
            if cv == "GOOD" and key not in first_good:
                flag("client got GOOD but server has no intact copy")
            # If every copy reached the server with a garbled run id or seq, the
            # server's report carried it too, so the client could not match it.
            # NO REPORT is then expected, not a disagreement between the logs.
            report_lost_to_corruption = delivered and garbled_copies.get(key, 0) == copies.get(key, 0)
            if cv == "NO REPORT" and delivered and not report_lost_to_corruption:
                flag("client timed out but server did receive it (late report)")

        # arrival-order metrics on intact copies
        order = [s for _, s in sorted(arrivals.get(run, []))]
        reordered, highest = 0, -1
        for s in order:
            if s < highest:
                reordered += 1
            highest = max(highest, s)
        by_seq = [(s, (first_good[(run, s)] - sent[(run, s)]) * 1000) for s in seqs if (run, s) in first_good]
        ipdv = [abs(by_seq[i][1] - by_seq[i - 1][1]) for i in range(1, len(by_seq))]
        n = len(seqs)
        received = sum(1 for s in seqs if (run, s) in first_good)
        vc = [verdict.get((run, s)) for s in seqs]
        all_acts = [a for s in seqs for a in actions.get((run, s), [])]
        # Goodput: bytes of intact messages delivered, over first send to last intact arrival.
        good_seqs = [s for s in seqs if (run, s) in first_good]
        duration = (max(first_good[(run, s)] for s in good_seqs) - min(sent[(run, s)] for s in seqs)) if good_seqs else None
        good_bytes = sum(sent_bytes.get((run, s), 0) for s in good_seqs)
        goodput = round(good_bytes * 8 / duration / 1e6, 3) if duration and good_bytes else None
        summaries.append({
            "run": run, "proto": info["proto"], "cc": info.get("cc"), "series": series_of(info["proto"], info.get("cc")),
            "label": info["label"], "rate": info.get("rate"), "sent": n,
            "duration_s": round(duration, 3) if duration else None, "goodput_mbps": goodput,
            "received_intact": received, "loss_pct": pct(n - received, n),
            "bad_copies": sum(bad_seen.get((run, s), 0) for s in seqs),
            "duplicates": sum(max(0, copies.get((run, s), 0) - 1) for s in seqs),
            "reordered": reordered, "reordered_pct": pct(reordered, len(order)),
            "delay_mean_ms": round(statistics.fmean(delays), 3) if delays else None,
            "delay_p50_ms": round(statistics.median(delays), 3) if delays else None,
            "delay_p95_ms": round(sorted(delays)[int(0.95 * (len(delays) - 1))], 3) if delays else None,
            "delay_max_ms": round(max(delays), 3) if delays else None,
            "jitter_ms": round(statistics.fmean(ipdv), 3) if ipdv else None,
            "good": vc.count("GOOD"), "bad": vc.count("BAD"), "no_report": vc.count("NO REPORT"),
            "router_packets": pkt_seen.get(run, 0), "router_dropped_packets": pkt_dropped.get(run, 0),
            "router_delayed": all_acts.count("delayed"),
            # TCP: data segments the router saw again with the same sequence number
            "tcp_retransmitted_segments": tcp_retx.get(run, 0) if info["proto"] == "tcp" else None,
            "tcp_split_messages": sum(1 for n in split_notes if n["run"] == run) if info["proto"] == "tcp" else None,
        })
    return summaries, messages, mismatches


def write_csv(path: Path, rows: list[dict]) -> None:
    if not rows:
        return
    with path.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0].keys()))
        w.writeheader()
        w.writerows(rows)


def parse_label(label: str) -> tuple[str, float] | None:
    if "=" not in label:
        return None
    name, _, value = label.partition("=")
    try:
        return name.strip(), float(value)
    except ValueError:
        return None


def style(ax: Any) -> None:
    ax.grid(True, color=GRID, linewidth=0.8)
    ax.set_axisbelow(True)
    for side in ("top", "right"):
        ax.spines[side].set_visible(False)
    for side in ("left", "bottom"):
        ax.spines[side].set_color(INK2)
    ax.tick_params(colors=INK2, labelsize=9)


def plot(summaries: list[dict], messages: list[dict], out: Path) -> list[Path]:
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    made: list[Path] = []
    # 1. Sweep graphs: one panel per metric, x = the setting, one line per protocol.
    groups: dict[str, dict[str, list[tuple[float, dict]]]] = defaultdict(lambda: defaultdict(list))
    for s in summaries:
        parsed = parse_label(s["label"] or "")
        if parsed:
            groups[parsed[0]][s["series"]].append((parsed[1], s))
    metrics = [("goodput_mbps", "Goodput (Mbit/s)"), ("loss_pct", "Lost messages (%)"),
               ("delay_mean_ms", "Mean delay (ms)"), ("jitter_ms", "Jitter (ms)"),
               ("reordered_pct", "Reordered (%)")]
    for name, by_proto in groups.items():
        if max(len({x for x, _ in pts}) for pts in by_proto.values()) < 2:
            continue
        # Leave out a metric that is zero for every run (e.g. reordering under pure loss).
        # Goodput only means something for bulk runs (--rate 0); paced runs just echo the send rate.
        bulk = any(s.get("rate") == 0 for pts in by_proto.values() for _, s in pts)
        shown = [(k, t) for k, t in metrics
                 if (k != "goodput_mbps" or bulk)
                 and any((s[k] or 0) != 0 for pts in by_proto.values() for _, s in pts)]
        fig, axes = plt.subplots(1, len(shown), figsize=(4 * len(shown), 3.4), constrained_layout=True, squeeze=False)
        axes = axes[0]
        for ax, (key, title) in zip(axes, shown):
            for series in ordered_series(by_proto):
                pts = sorted(by_proto.get(series, []), key=lambda p: p[0])
                xs = [x for x, s in pts if s[key] is not None]
                ys = [s[key] for x, s in pts if s[key] is not None]
                if xs:
                    name_ = SERIES_NAME.get(series, f"TCP {series}")
                    ax.plot(xs, ys, color=color_of(series), linewidth=2, marker="o", markersize=6,
                            markeredgecolor="white", markeredgewidth=1.5, label=name_)
                    ax.annotate(name_, (xs[-1], ys[-1]), xytext=(6, 0), textcoords="offset points",
                                va="center", fontsize=9, color=INK)
            ax.set_title(title, fontsize=10, color=INK, loc="left")
            ax.set_xlabel(name, fontsize=9, color=INK2)
            style(ax)
        axes[0].legend(frameon=False, fontsize=9)
        has_cc = any(k not in ("udp", "tcp") for k in by_proto)
        what = "TCP congestion control" if has_cc and "udp" not in by_proto else "UDP vs TCP"
        fig.suptitle(f"{what} as {name} increases", fontsize=12, color=INK, x=0.01, ha="left")
        path = out / f"sweep_{name}.png"
        fig.savefig(path, dpi=200)
        plt.close(fig)
        made.append(path)

    # 2. Per-label delay timeline: delay of each message by seq, UDP and TCP side by side.
    by_label: dict[str, dict[str, list[dict]]] = defaultdict(lambda: defaultdict(list))
    for msg in messages:
        by_label[msg["label"]][msg.get("series") or msg["proto"]].append(msg)
    for label, by_proto in by_label.items():
        protos = ordered_series(by_proto)
        fig, axes = plt.subplots(1, len(protos), figsize=(6 * len(protos), 3.4), sharey=True,
                                 constrained_layout=True, squeeze=False)
        for ax, proto in zip(axes[0], protos):
            rows = by_proto[proto]
            got = [r for r in rows if r["delay_ms"] is not None]
            lost = [r["seq"] for r in rows if r["delay_ms"] is None]
            ax.scatter([r["seq"] for r in got], [r["delay_ms"] for r in got], s=12, color=color_of(proto),
                       edgecolors="none", label="delivered")
            if lost:
                ax.scatter(lost, [0] * len(lost), marker="x", s=20, color=INK, linewidths=1, label=f"lost ({len(lost)})")
                ax.legend(frameon=False, fontsize=8, loc="upper left")
            ax.set_title(f"{SERIES_NAME.get(proto, 'TCP ' + proto)}  ({label})", fontsize=10, color=INK, loc="left")
            ax.set_xlabel("message seq", fontsize=9, color=INK2)
            style(ax)
        axes[0][0].set_ylabel("one-way delay (ms)", fontsize=9, color=INK2)
        safe = "".join(c if c.isalnum() or c in "-_." else "_" for c in label) or "unlabelled"
        path = out / f"delay_{safe}.png"
        fig.savefig(path, dpi=200)
        plt.close(fig)
        made.append(path)
    return made


def main() -> int:
    p = argparse.ArgumentParser(description="Join client/router/server logs and graph UDP vs TCP")
    p.add_argument("--client", nargs="+", required=True)
    p.add_argument("--server", nargs="+", required=True)
    p.add_argument("--router", nargs="*", default=[], help="router JSONL log(s); optional for baselines")
    p.add_argument("--out", default="results")
    p.add_argument("--no-graphs", action="store_true")
    a = p.parse_args()

    summaries, messages, mismatches = analyse(read_jsonl(a.client), read_jsonl(a.server), read_jsonl(a.router))
    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    write_csv(out / "summary.csv", summaries)
    write_csv(out / "messages.csv", messages)
    write_csv(out / "mismatches.csv", mismatches)

    cols = ["label", "series", "sent", "loss_pct", "delay_mean_ms", "delay_p95_ms", "good", "no_report", "router_dropped_packets", "tcp_retransmitted_segments", "tcp_split_messages"]
    print("  ".join(f"{c:>14}" for c in cols))
    for s in sorted(summaries, key=lambda s: (s["label"], s["proto"])):
        print("  ".join(f"{str(s[c]):>14}" for c in cols))
    print(f"\nthree-way mismatches: {len(mismatches)}" + (f" (see {out / 'mismatches.csv'})" if mismatches else ""))
    if not a.router:
        print("note: no router log given, so router columns and router checks are empty")
    if not a.no_graphs:
        for path in plot(summaries, messages, out):
            print(f"graph: {path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
