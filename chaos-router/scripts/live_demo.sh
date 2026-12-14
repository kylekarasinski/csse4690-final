#!/usr/bin/env bash
# Live demo on one machine, driven by you from the control CLI.
#
# Builds the vm1 / router / vm2 topology in network namespaces (the 10.0.x.x
# addresses only exist inside them), starts the router, the vm2 server and a
# steady UDP and TCP stream from vm1, then opens the control CLI shell.
# Leave the shell (quit, or Ctrl-D) and everything is stopped and removed.
#
#   sudo ./scripts/live_demo.sh                       # interactive shell
#   sudo ./scripts/live_demo.sh --script control/demo_script.txt --keep-going
#
# Any arguments are passed to control/control_cli.py. Watch the other programs
# from other terminals with the tail commands printed at start-up.
set -euo pipefail

R="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
PY="${PYTHON:-${R}/.venv/bin/python}"
LOGS="${LOGS:-${R}/logs/live}"
RATE="${RATE:-5}"
PID="$$"
C="lv-c-${PID}"; RT="lv-r-${PID}"; S="lv-s-${PID}"
PIDS=()

if [[ ${EUID} -ne 0 ]]; then
	echo "run with sudo: sudo ./scripts/live_demo.sh" >&2
	exit 1
fi

cleanup() {
	for p in "${PIDS[@]}"; do kill "${p}" 2>/dev/null || true; done
	wait 2>/dev/null || true
	for ns in "${C}" "${RT}" "${S}"; do ip netns del "${ns}" 2>/dev/null || true; done
	[[ -n "${SUDO_USER:-}" ]] && chown -R "${SUDO_USER}" "${LOGS}" 2>/dev/null || true
	echo "stopped. Logs of this run:"
	"${PY}" -c 'import sys; sys.path.insert(0, "control"); import control_cli as c; print("\n".join(c.log_lines(sys.argv[1])))' "${LOGS}" || true
}
trap cleanup EXIT

rm -rf "${LOGS}"; mkdir -p "${LOGS}"
cd "${R}"

# ---- topology ----
for ns in "${C}" "${RT}" "${S}"; do ip netns add "${ns}"; done
ip link add "lc${PID}" type veth peer name "ll${PID}"
ip link add "lr${PID}" type veth peer name "ls${PID}"
ip link add "lm${PID}" type veth peer name "ln${PID}"
ip link set "lc${PID}" netns "${C}"; ip link set "ll${PID}" netns "${RT}"
ip link set "lr${PID}" netns "${RT}"; ip link set "ls${PID}" netns "${S}"
ip link set "lm${PID}" netns "${C}"; ip link set "ln${PID}" netns "${S}"
ip -n "${C}" addr add 10.0.1.2/24 dev "lc${PID}"
ip -n "${RT}" addr add 10.0.1.1/24 dev "ll${PID}"
ip -n "${RT}" addr add 10.0.2.1/24 dev "lr${PID}"
ip -n "${S}" addr add 10.0.2.2/24 dev "ls${PID}"
ip -n "${C}" addr add 10.0.9.2/24 dev "lm${PID}"   # management link: reports vm2 -> vm1
ip -n "${S}" addr add 10.0.9.3/24 dev "ln${PID}"
for item in "${C}:lo" "${C}:lc${PID}" "${C}:lm${PID}" "${RT}:lo" "${RT}:ll${PID}" "${RT}:lr${PID}" "${S}:lo" "${S}:ls${PID}" "${S}:ln${PID}"; do
	ip -n "${item%%:*}" link set "${item#*:}" up
done
# Checksum offload off, or packets the router rewrites are discarded on arrival.
ip netns exec "${C}" ethtool -K "lc${PID}" tx off tso off gso off >/dev/null
ip netns exec "${S}" ethtool -K "ls${PID}" tx off tso off gso off >/dev/null
ip -n "${C}" route add default via 10.0.1.1
ip -n "${S}" route add default via 10.0.2.1
ip netns exec "${RT}" sysctl -q -w net.ipv4.ip_forward=1
ip netns exec "${RT}" iptables -A FORWARD -s 10.0.1.2 -d 10.0.2.2 -j NFQUEUE --queue-num 0 --queue-bypass

# ---- router, vm2 server, vm1 streams ----
ip netns exec "${RT}" "${PY}" -u chaos.py --log "${LOGS}/router.jsonl" >"${LOGS}/router.out" 2>&1 & PIDS+=($!)
ip netns exec "${S}" "${PY}" -u apps/server.py --host 10.0.2.2 --report-host 10.0.9.3 --log "${LOGS}/server.jsonl" >"${LOGS}/server.out" 2>&1 & PIDS+=($!)
for ((i = 0; i < 50; i++)); do
	grep -q '"status": "running"' "${LOGS}/router.out" 2>/dev/null && grep -q "reports 10.0.9.3" "${LOGS}/server.out" 2>/dev/null && break
	sleep 0.1
done
if ! grep -q '"status": "running"' "${LOGS}/router.out"; then
	echo "router did not start:" >&2; cat "${LOGS}/router.out" >&2; exit 1
fi
for proto in udp tcp; do
	ip netns exec "${C}" "${PY}" -u apps/client.py --proto "${proto}" --server 10.0.2.2 --report-server 10.0.9.3 \
		--count 1000000 --rate "${RATE}" --label live --log "${LOGS}/client.jsonl" >"${LOGS}/${proto}.out" 2>&1 & PIDS+=($!)
done
[[ -n "${SUDO_USER:-}" ]] && chown -R "${SUDO_USER}" "${LOGS}" || true

cat <<EOF

Running: router, vm2 server, vm1 UDP stream (port 5000) and TCP stream (port 5001), ${RATE} msg/s each.
Watch them in other terminals:
  tail -f ${LOGS}/udp.out       # vm1 UDP reports: GOOD / BAD / NO REPORT
  tail -f ${LOGS}/tcp.out       # vm1 TCP reports
  tail -f ${LOGS}/server.out    # vm2 hash checks
  tail -f ${LOGS}/router.jsonl  # router decisions, one line per packet
Try:  filter proto=udp port=5000   drop 5   corrupt flip 30   intercept   list   pass   help
      results   (run statistics)      logs   (where every log of this run lives)
Leave the shell (quit or Ctrl-D) to stop everything.

EOF

# The control CLI runs inside the router namespace and talks to the router on localhost.
ip netns exec "${RT}" "${PY}" control/control_cli.py --host 127.0.0.1 --logs "${LOGS}" "$@" || true

# Final statistics, before everything is stopped.
echo
ip netns exec "${RT}" "${PY}" control/control_cli.py --host 127.0.0.1 --logs "${LOGS}" --no-color results || true
