#!/usr/bin/env bash
# Live demo on one machine, driven by you from the control panel or the CLI.
#
# Builds the vm1 / router / vm2 topology in network namespaces (the 10.0.x.x
# addresses only exist inside them), starts the router, the vm2 server, a
# steady UDP and TCP stream from vm1 and the point-and-click control panel
# (http://127.0.0.1:8080), then opens the control CLI shell.
# Leave the shell (quit, or Ctrl-D) and everything is stopped and removed.
#
#   sudo ./scripts/live_demo.sh --gui                 # control panel only, opened in the browser
#   sudo ./scripts/live_demo.sh                       # control panel and CLI shell
#   sudo ./scripts/live_demo.sh --script control/demo_script.txt --keep-going
#
# Other arguments are passed to control/control_cli.py. Watch the other programs
# from other terminals with the tail commands printed at start-up.
set -euo pipefail

R="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
PY="${PYTHON:-${R}/.venv/bin/python}"
LOGS="${LOGS:-${R}/logs/live}"
RATE="${RATE:-5}"
GUI_PORT="${GUI_PORT:-8080}"
GUI_ONLY=0
if [[ "${1:-}" == "--gui" ]]; then GUI_ONLY=1; shift; fi
# The router's control port is reachable from this computer (for the browser
# panel) over one extra link; its 10.0.8.0/30 addresses exist only on that link.
CTRL=10.0.8.2
PID="$$"
C="lv-c-${PID}"; RT="lv-r-${PID}"; S="lv-s-${PID}"
PIDS=()

if [[ ${EUID} -ne 0 ]]; then
	echo "run with sudo: sudo ./scripts/live_demo.sh" >&2
	exit 1
fi

cleanup() {
	for p in "${PIDS[@]}"; do kill "${p}" 2>/dev/null || true; done
	# Anything still running inside the namespaces (a client between restarts).
	for ns in "${C}" "${RT}" "${S}"; do ip netns pids "${ns}" 2>/dev/null | xargs -r kill 2>/dev/null || true; done
	wait 2>/dev/null || true
	for ns in "${C}" "${RT}" "${S}"; do ip netns del "${ns}" 2>/dev/null || true; done
	[[ -n "${SUDO_USER:-}" ]] && chown -R "${SUDO_USER}" "${LOGS}" 2>/dev/null || true
	echo "stopped. Logs of this run:"
	"${PY}" -c 'import sys; sys.path.insert(0, "control"); import control_cli as c; print("\n".join(c.log_lines(sys.argv[1])))' "${LOGS}" || true
}
trap cleanup EXIT
# Closing the terminal or Ctrl-C must also clean up, or the namespaces stay behind.
trap 'exit 130' INT TERM HUP

# Namespaces left by an earlier run that did not clean up (its script is gone).
# They matter: their link to this computer has the same 10.0.8.1 address, so the
# control panel would talk to that dead router instead of this one.
for ns in $(ip netns list | awk '/^lv-[crs]-[0-9]+/ {print $1}'); do
	owner="${ns##*-}"
	[[ "${owner}" == "${PID}" ]] && continue
	if kill -0 "${owner}" 2>/dev/null; then
		echo "another live demo is already running (process ${owner}); stop it first (press Enter in its terminal)" >&2
		trap - EXIT; exit 1
	else
		ip netns pids "${ns}" 2>/dev/null | xargs -r kill 2>/dev/null || true
		ip netns del "${ns}" 2>/dev/null && echo "removed ${ns}, left over from an earlier run"
	fi
done

rm -rf "${LOGS}"; mkdir -p "${LOGS}"
cd "${R}"

# ---- topology ----
for ns in "${C}" "${RT}" "${S}"; do ip netns add "${ns}"; done
ip link add "lc${PID}" type veth peer name "ll${PID}"
ip link add "lr${PID}" type veth peer name "ls${PID}"
ip link add "lm${PID}" type veth peer name "ln${PID}"
ip link add "lh${PID}" type veth peer name "lg${PID}"   # this computer <-> router control
ip link set "lc${PID}" netns "${C}"; ip link set "ll${PID}" netns "${RT}"
ip link set "lr${PID}" netns "${RT}"; ip link set "ls${PID}" netns "${S}"
ip link set "lm${PID}" netns "${C}"; ip link set "ln${PID}" netns "${S}"
ip link set "lg${PID}" netns "${RT}"
ip -n "${C}" addr add 10.0.1.2/24 dev "lc${PID}"
ip -n "${RT}" addr add 10.0.1.1/24 dev "ll${PID}"
ip -n "${RT}" addr add 10.0.2.1/24 dev "lr${PID}"
ip -n "${S}" addr add 10.0.2.2/24 dev "ls${PID}"
ip -n "${C}" addr add 10.0.9.2/24 dev "lm${PID}"   # management link: reports vm2 -> vm1
ip -n "${S}" addr add 10.0.9.3/24 dev "ln${PID}"
ip -n "${RT}" addr add "${CTRL}/30" dev "lg${PID}"
ip addr add 10.0.8.1/30 dev "lh${PID}"
ip link set "lh${PID}" up
for item in "${C}:lo" "${C}:lc${PID}" "${C}:lm${PID}" "${RT}:lo" "${RT}:ll${PID}" "${RT}:lr${PID}" "${RT}:lg${PID}" "${S}:lo" "${S}:ls${PID}" "${S}:ln${PID}"; do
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
ip netns exec "${RT}" "${PY}" -u chaos.py --control-host "${CTRL}" --log "${LOGS}/router.jsonl" >"${LOGS}/router.out" 2>&1 & PIDS+=($!)
ip netns exec "${S}" "${PY}" -u apps/server.py --host 10.0.2.2 --report-host 10.0.9.3 --log "${LOGS}/server.jsonl" >"${LOGS}/server.out" 2>&1 & PIDS+=($!)
for ((i = 0; i < 50; i++)); do
	grep -q '"status": "running"' "${LOGS}/router.out" 2>/dev/null && grep -q "reports 10.0.9.3" "${LOGS}/server.out" 2>/dev/null && break
	sleep 0.1
done
if ! grep -q '"status": "running"' "${LOGS}/router.out"; then
	echo "router did not start:" >&2; cat "${LOGS}/router.out" >&2; exit 1
fi
# One steady stream per protocol. If its connection ends (the `reset` command
# cuts TCP), a new one starts after a short pause, as an application would
# reconnect; the pause keeps the cut visible.
stream() {  # stream <proto>
	local proto="$1" child=""
	trap '[[ -n "${child}" ]] && kill "${child}" 2>/dev/null; exit 0' TERM
	while true; do
		ip netns exec "${C}" "${PY}" -u apps/client.py --proto "${proto}" --server 10.0.2.2 --report-server 10.0.9.3 \
			--count 1000000 --rate "${RATE}" --label live --log "${LOGS}/client.jsonl" >>"${LOGS}/${proto}.out" 2>&1 &
		child=$!
		wait "${child}" || true
		child=""
		echo "--- connection ended; reconnecting in ${RECONNECT_S} s ---" >>"${LOGS}/${proto}.out"
		sleep "${RECONNECT_S}" & wait $! || true
	done
}
RECONNECT_S="${RECONNECT_S:-3}"
for proto in udp tcp; do
	stream "${proto}" & PIDS+=($!)
done
[[ -n "${SUDO_USER:-}" ]] && chown -R "${SUDO_USER}" "${LOGS}" || true

# ---- control panel: served to this computer only, run as you rather than root ----
as_user() { if [[ -n "${SUDO_USER:-}" ]]; then sudo -u "${SUDO_USER}" "$@"; else "$@"; fi; }
# A control panel left over from an earlier run holds the port: stop it.
pkill -f "gui/gui_server.py --router ${CTRL}" 2>/dev/null && sleep 0.5 || true
# Started directly (not through as_user) so $! is the panel itself and cleanup stops it.
# If the port is taken by something else, try the next few.
GUI_PID=""
for ((port = GUI_PORT; port < GUI_PORT + 10; port++)); do
	if [[ -n "${SUDO_USER:-}" ]]; then
		sudo -u "${SUDO_USER}" "${PY}" -u gui/gui_server.py --router "${CTRL}" --logs "${LOGS}" --port "${port}" >"${LOGS}/gui.out" 2>&1 &
	else
		"${PY}" -u gui/gui_server.py --router "${CTRL}" --logs "${LOGS}" --port "${port}" >"${LOGS}/gui.out" 2>&1 &
	fi
	GUI_PID=$!
	for ((i = 0; i < 30; i++)); do
		grep -q "open http" "${LOGS}/gui.out" 2>/dev/null && break
		kill -0 "${GUI_PID}" 2>/dev/null || break
		sleep 0.1
	done
	if grep -q "open http" "${LOGS}/gui.out"; then
		PIDS+=("${GUI_PID}")
		GUI_PORT="${port}"
		break
	fi
	kill "${GUI_PID}" 2>/dev/null || true
	GUI_PID=""
done
URL="http://127.0.0.1:${GUI_PORT}"
if [[ -z "${GUI_PID}" ]]; then
	echo "control panel did not start:" >&2; cat "${LOGS}/gui.out" >&2
	(( GUI_ONLY )) && exit 1
fi

if (( GUI_ONLY )); then
	as_user xdg-open "${URL}" >/dev/null 2>&1 &
	echo
	echo "Chaos Router is running."
	echo "  Control panel:    ${URL}   (open it in a web browser if it did not open by itself)"
	echo "  Logs of this run: ${LOGS}"
	echo
	read -r -p "Press Enter here to stop everything. " _ || true
	exit 0
fi

echo
echo "Running: router, vm2 server, vm1 UDP stream (port 5000) and TCP stream (port 5001), ${RATE} msg/s each."
echo "Control panel in a web browser: ${URL}"
echo "Watch the programs in other terminals:"
echo "  tail -f ${LOGS}/udp.out       # vm1 UDP reports: GOOD / BAD / NO REPORT"
echo "  tail -f ${LOGS}/tcp.out       # vm1 TCP reports"
echo "  tail -f ${LOGS}/server.out    # vm2 hash checks"
echo "  tail -f ${LOGS}/router.jsonl  # router decisions, one line per packet"
echo "Try:  filter proto=udp port=5000   drop 5   corrupt flip 30   intercept   list   pass   help"
echo "      results   (run statistics)      logs   (where every log of this run lives)"
echo "Leave the shell (quit or Ctrl-D) to stop everything."
echo

# The control CLI runs inside the router namespace.
ip netns exec "${RT}" "${PY}" control/control_cli.py --host "${CTRL}" --logs "${LOGS}" "$@" || true

# Final statistics, before everything is stopped.
echo
ip netns exec "${RT}" "${PY}" control/control_cli.py --host "${CTRL}" --logs "${LOGS}" --no-color results || true
