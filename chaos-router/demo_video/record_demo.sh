#!/usr/bin/env bash
# Records a live run of the demo for demo_video/render_demo.py.
# Builds the namespace topology, starts the real router, Christopher's server and
# a steady UDP and TCP client stream, then plays video_script.txt through
# Cassius's control CLI. Every program writes to its own file in OUT; a capture
# loop notes each file's size 5 times a second, so the renderer can show
# exactly what each window held at that moment.
#
# Needs root, or an unprivileged user namespace:
#   sudo ./demo_video/record_demo.sh [OUT]
#   unshare -rnm --propagation private bash -c \
#       'mount -t tmpfs none /run && mkdir -p /run/netns && ./demo_video/record_demo.sh'
set -euo pipefail

HERE="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
R="$(cd -- "${HERE}/.." && pwd)"
PY="${PYTHON:-${R}/.venv/bin/python}"
OUT="${1:-${HERE}/recording}"
FPS=5
PID="$$"
C="dv-c-${PID}"; RT="dv-r-${PID}"; S="dv-s-${PID}"
PIDS=()

cleanup() {
	for p in "${PIDS[@]}"; do kill "${p}" 2>/dev/null || true; done
	wait 2>/dev/null || true
	for ns in "${C}" "${RT}" "${S}"; do ip netns del "${ns}" 2>/dev/null || true; done
}
trap cleanup EXIT

rm -rf "${OUT}"; mkdir -p "${OUT}"
cd "${R}"

# ---- topology: same addresses as test_namespaces.sh, with a management link ----
for ns in "${C}" "${RT}" "${S}"; do ip netns add "${ns}"; done
ip link add "dc${PID}" type veth peer name "dl${PID}"
ip link add "dr${PID}" type veth peer name "ds${PID}"
ip link add "dm${PID}" type veth peer name "dn${PID}"
ip link set "dc${PID}" netns "${C}"; ip link set "dl${PID}" netns "${RT}"
ip link set "dr${PID}" netns "${RT}"; ip link set "ds${PID}" netns "${S}"
ip link set "dm${PID}" netns "${C}"; ip link set "dn${PID}" netns "${S}"
ip -n "${C}" addr add 10.0.1.2/24 dev "dc${PID}"
ip -n "${RT}" addr add 10.0.1.1/24 dev "dl${PID}"
ip -n "${RT}" addr add 10.0.2.1/24 dev "dr${PID}"
ip -n "${S}" addr add 10.0.2.2/24 dev "ds${PID}"
ip -n "${C}" addr add 10.0.9.2/24 dev "dm${PID}"
ip -n "${S}" addr add 10.0.9.3/24 dev "dn${PID}"
for item in "${C}:lo" "${C}:dc${PID}" "${C}:dm${PID}" "${RT}:lo" "${RT}:dl${PID}" "${RT}:dr${PID}" "${S}:lo" "${S}:ds${PID}" "${S}:dn${PID}"; do
	ip -n "${item%%:*}" link set "${item#*:}" up
done
# Offloads off (plan section 4): with checksum offload the receiver discards a
# packet the router rewrote, so flip and edit would look like flip-bad.
ip netns exec "${C}" ethtool -K "dc${PID}" tx off tso off gso off >/dev/null
ip netns exec "${S}" ethtool -K "ds${PID}" tx off tso off gso off >/dev/null
ip -n "${C}" route add default via 10.0.1.1
ip -n "${S}" route add default via 10.0.2.1
ip netns exec "${RT}" sysctl -q -w net.ipv4.ip_forward=1
# Only vm1 -> vm2 data is chaos-controlled (plan A4); reports use the management link.
ip netns exec "${RT}" iptables -A FORWARD -s 10.0.1.2 -d 10.0.2.2 -j NFQUEUE --queue-num 0 --queue-bypass

# ---- programs ----
ip netns exec "${RT}" "${PY}" -u chaos.py --log "${OUT}/router.jsonl" >"${OUT}/router.out" 2>&1 & PIDS+=($!)
ip netns exec "${S}" "${PY}" -u apps/server.py --host 10.0.2.2 --report-host 10.0.9.3 --log "${OUT}/server.jsonl" >"${OUT}/server.out" 2>&1 & PIDS+=($!)
for ((i = 0; i < 50; i++)); do
	grep -q '"status": "running"' "${OUT}/router.out" 2>/dev/null && grep -q "reports 10.0.9.3" "${OUT}/server.out" 2>/dev/null && break
	sleep 0.1
done

# Capture loop: one line per tick with every file's current size.
"${PY}" - "${OUT}" "${FPS}" <<'PY' & PIDS+=($!)
import json, os, sys, time
out, fps = sys.argv[1], float(sys.argv[2])
names = ("control.out", "udp.out", "tcp.out", "router.jsonl", "server.out")
with open(os.path.join(out, "frames.jsonl"), "w") as f:
    start = time.time()
    while True:
        sizes = {n: os.path.getsize(os.path.join(out, n)) if os.path.exists(os.path.join(out, n)) else 0 for n in names}
        f.write(json.dumps({"t": round(time.time() - start, 3), "wall": time.time(), "sizes": sizes}) + "\n")
        f.flush()
        time.sleep(1 / fps)
PY

touch "${OUT}/control.out"
sleep 1
client() {  # client <proto> <timeout>
	ip netns exec "${C}" "${PY}" -u apps/client.py --proto "$1" --server 10.0.2.2 --report-server 10.0.9.3 \
		--count 100000 --rate 5 --timeout "$2" --label demo --log "${OUT}/client.jsonl" >"${OUT}/$1.out" 2>&1
}
client udp 4 & PIDS+=($!)
client tcp 8 & PIDS+=($!)
sleep 4

# The demo itself, driven from the control CLI inside the router namespace.
ip netns exec "${RT}" "${PY}" -u control/control_cli.py --host 127.0.0.1 --no-color --ping-interval 0 \
	--script "${HERE}/video_script.txt" --keep-going >"${OUT}/control.out" 2>&1 || true
sleep 3
# Leave the recording owned by the user who ran sudo, not root.
[[ -n "${SUDO_USER:-}" ]] && chown -R "${SUDO_USER}" "${OUT}" || true
echo "recorded to ${OUT}"
