#!/usr/bin/env bash
# Runs the UDP vs TCP experiment sweep through the real NFQUEUE router in
# three network namespaces, then joins the logs and draws the graphs.
#   client (10.0.1.2) <-> router (10.0.1.1 / 10.0.2.1) <-> server (10.0.2.2)
# Namespaces share one kernel clock, so one-way delay is valid here.
#
# Usage:  sudo ./scripts/run_experiments.sh
# Options (environment variables):
#   SETTING=loss VALUES="0 5 10 20 30"   which control command to sweep, and its values
#   COUNT=200 RATE=20                    messages per run, messages per second
#   BASE='{"cmd":"pass"}'                command sent before each run (resets effects)
#   OUT=results/<timestamp>              where logs, CSVs and graphs go
# Examples:
#   sudo SETTING=delay VALUES="0 50 100 200" ./scripts/run_experiments.sh
#   sudo SETTING=jitter VALUES="0 20 50" BASE='{"cmd":"delay","value":100}' ./scripts/run_experiments.sh
set -euo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
ROUTER_DIR="$(cd -- "${SCRIPT_DIR}/.." && pwd)"
PYTHON="${PYTHON:-${ROUTER_DIR}/.venv/bin/python}"
SETTING="${SETTING:-loss}"
VALUES="${VALUES:-0 5 10 20 30}"
COUNT="${COUNT:-200}"
RATE="${RATE:-20}"
DEFAULT_BASE='{"cmd":"pass"}'
BASE="${BASE:-${DEFAULT_BASE}}"
OUT="${OUT:-${ROUTER_DIR}/results/$(date +%Y%m%d-%H%M%S)-${SETTING}}"
REPORT_PORT=5002
CONTROL_PORT=9003

PID="$$"
CLIENT_NS="ex-client-${PID}"; ROUTER_NS="ex-router-${PID}"; SERVER_NS="ex-server-${PID}"
CLIENT_VETH="xc${PID}"; ROUTER_LEFT_VETH="xl${PID}"; ROUTER_RIGHT_VETH="xr${PID}"; SERVER_VETH="xs${PID}"
ROUTER_PID=""; SERVER_PID=""

cleanup() {
	for pid in "${ROUTER_PID}" "${SERVER_PID}"; do
		if [[ -n "${pid}" ]] && kill -0 "${pid}" 2>/dev/null; then
			kill -TERM "${pid}" 2>/dev/null || true
			wait "${pid}" 2>/dev/null || true
		fi
	done
	for ns in "${CLIENT_NS}" "${ROUTER_NS}" "${SERVER_NS}"; do
		ip netns del "${ns}" 2>/dev/null || true
	done
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

if [[ "${EUID}" -ne 0 ]]; then
	echo "Run with sudo: sudo ./scripts/run_experiments.sh" >&2
	exit 1
fi
"${PYTHON}" -c 'from netfilterqueue import NetfilterQueue' || { echo "NetfilterQueue missing in ${PYTHON}" >&2; exit 1; }
mkdir -p "${OUT}"

# ---- topology (same layout as test_namespaces.sh) ----
for ns in "${CLIENT_NS}" "${ROUTER_NS}" "${SERVER_NS}"; do ip netns add "${ns}"; done
ip link add "${CLIENT_VETH}" type veth peer name "${ROUTER_LEFT_VETH}"
ip link set "${CLIENT_VETH}" netns "${CLIENT_NS}"
ip link set "${ROUTER_LEFT_VETH}" netns "${ROUTER_NS}"
ip link add "${ROUTER_RIGHT_VETH}" type veth peer name "${SERVER_VETH}"
ip link set "${ROUTER_RIGHT_VETH}" netns "${ROUTER_NS}"
ip link set "${SERVER_VETH}" netns "${SERVER_NS}"
ip -n "${CLIENT_NS}" address add 10.0.1.2/24 dev "${CLIENT_VETH}"
ip -n "${ROUTER_NS}" address add 10.0.1.1/24 dev "${ROUTER_LEFT_VETH}"
ip -n "${ROUTER_NS}" address add 10.0.2.1/24 dev "${ROUTER_RIGHT_VETH}"
ip -n "${SERVER_NS}" address add 10.0.2.2/24 dev "${SERVER_VETH}"
for item in \
	"${CLIENT_NS} lo" "${CLIENT_NS} ${CLIENT_VETH}" \
	"${ROUTER_NS} lo" "${ROUTER_NS} ${ROUTER_LEFT_VETH}" "${ROUTER_NS} ${ROUTER_RIGHT_VETH}" \
	"${SERVER_NS} lo" "${SERVER_NS} ${SERVER_VETH}"; do
	read -r namespace interface <<<"${item}"
	ip -n "${namespace}" link set "${interface}" up
done
ip -n "${CLIENT_NS}" route add default via 10.0.1.1
ip -n "${SERVER_NS}" route add default via 10.0.2.1
# Offloads off so packet sizes and checksums are what the router sees.
ip netns exec "${CLIENT_NS}" ethtool -K "${CLIENT_VETH}" tx off tso off gso off >/dev/null 2>&1 || true
ip netns exec "${SERVER_NS}" ethtool -K "${SERVER_VETH}" tx off tso off gso off >/dev/null 2>&1 || true

ip netns exec "${ROUTER_NS}" sysctl -q -w net.ipv4.ip_forward=1
# No management network in namespaces, so the report channel crosses the router.
# This ACCEPT rule sits above the NFQUEUE rule so reports are never chaos-controlled.
ip netns exec "${ROUTER_NS}" iptables -A FORWARD -p tcp --dport "${REPORT_PORT}" -j ACCEPT
ip netns exec "${ROUTER_NS}" iptables -A FORWARD -s 10.0.1.2 -d 10.0.2.2 -j NFQUEUE --queue-num 0 --queue-bypass

# ---- start router and server ----
ip netns exec "${ROUTER_NS}" "${PYTHON}" "${ROUTER_DIR}/chaos.py" --log "${OUT}/router.jsonl" >"${OUT}/router.out" 2>&1 &
ROUTER_PID=$!
ip netns exec "${SERVER_NS}" "${PYTHON}" "${ROUTER_DIR}/apps/server.py" --log "${OUT}/server.jsonl" >"${OUT}/server.out" 2>&1 &
SERVER_PID=$!
for ((i = 0; i < 50; i++)); do
	grep -q '"status": "running"' "${OUT}/router.out" 2>/dev/null && break
	sleep 0.1
done
grep -q '"status": "running"' "${OUT}/router.out" || { echo "router did not start:" >&2; cat "${OUT}/router.out" >&2; exit 1; }
sleep 0.5

control() {
	ip netns exec "${ROUTER_NS}" "${PYTHON}" - "$1" "${CONTROL_PORT}" <<'PY'
import json, socket, sys
with socket.create_connection(("127.0.0.1", int(sys.argv[2])), timeout=2) as c:
    c.sendall(sys.argv[1].encode() + b"\n")
    reply = json.loads(c.makefile("rb").readline())
if not reply.get("ok"):
    raise SystemExit(f"router rejected {sys.argv[1]}: {reply}")
print("router:", json.dumps(reply))
PY
}

# ---- sweep ----
for value in ${VALUES}; do
	for proto in udp tcp; do
		echo "=== ${SETTING}=${value} ${proto} ==="
		control '{"cmd":"pass"}'
		[[ "${BASE}" == "${DEFAULT_BASE}" ]] || control "${BASE}"
		control "{\"cmd\":\"${SETTING}\",\"value\":${value}}"
		ip netns exec "${CLIENT_NS}" "${PYTHON}" "${ROUTER_DIR}/apps/client.py" \
			--proto "${proto}" --server 10.0.2.2 --count "${COUNT}" --rate "${RATE}" \
			--label "${SETTING}=${value}" --log "${OUT}/client.jsonl" --quiet || echo "client run failed (${proto} ${SETTING}=${value})" >&2
	done
done
control '{"cmd":"pass"}'

kill -TERM "${ROUTER_PID}"; wait "${ROUTER_PID}" || true; ROUTER_PID=""
kill -TERM "${SERVER_PID}"; wait "${SERVER_PID}" 2>/dev/null || true; SERVER_PID=""

"${PYTHON}" "${ROUTER_DIR}/analysis/compare.py" --client "${OUT}/client.jsonl" --server "${OUT}/server.jsonl" \
	--router "${OUT}/router.jsonl" --out "${OUT}"
# Leave results owned by the user who ran sudo, not root.
[[ -n "${SUDO_USER:-}" ]] && chown -R "${SUDO_USER}" "${OUT}" || true
echo "results in ${OUT}"
