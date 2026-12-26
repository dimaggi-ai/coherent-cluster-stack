#!/bin/sh
set -eu

CHALLENGE_FILE="${M2_CHALLENGE_FILE:-/run/m2-challenge/frr_j4_challenge.json}"
OUT_DIR="${M2_TELEMETRY_DIR:-/run/m2-telemetry}"
RECEIPT="${M2_RECEIPT_FILE:-${OUT_DIR}/frr_j4_fault_receipt.json}"
CHALLENGE_WAIT_SECONDS="${M2_CHALLENGE_WAIT_SECONDS:-15}"
HOLD_SECONDS="${M2_HOLD_SECONDS:-120}"

case "${CHALLENGE_WAIT_SECONDS}" in
  ""|*[!0-9]*)
    echo "ERROR: M2_CHALLENGE_WAIT_SECONDS must be a non-negative integer" >&2
    exit 1
    ;;
esac

case "${HOLD_SECONDS}" in
  ""|*[!0-9]*)
    echo "ERROR: M2_HOLD_SECONDS must be a non-negative integer" >&2
    exit 1
    ;;
esac

json_str_field() {
  awk -v key="$1" '
    { buf = buf $0 }
    END {
      pat = "\"" key "\"[ \t\r\n]*:[ \t\r\n]*\"[^\"]*\""
      if (match(buf, pat)) {
        s = substr(buf, RSTART, RLENGTH)
        sub(/^[^:]*:[ \t\r\n]*"/, "", s)
        sub(/"$/, "", s)
        print s
      }
    }
  ' "$2"
}

is_valid_challenge() {
  printf '%s' "$1" | grep -Eq '^[0-9a-f]{32,128}$'
}

is_valid_id() {
  printf '%s' "$1" | grep -Eq '^[A-Za-z0-9][A-Za-z0-9._:-]{2,127}$'
}

# Avoid pre-challenge race (4-F6): NEVER inject fault or write receipt before a valid
# per-run harness challenge exists at CHALLENGE_FILE.
CHALLENGE=""
RUN_ID=""
CLUSTER_ID=""
SCHEMA_VER=""
START_EPOCH=$(date -u +%s)
DEADLINE_EPOCH=$((START_EPOCH + CHALLENGE_WAIT_SECONDS))

while :; do
  if [ -f "${CHALLENGE_FILE}" ] && [ -s "${CHALLENGE_FILE}" ]; then
    SCHEMA_VER=$(json_str_field "schema_version" "${CHALLENGE_FILE}" || true)
    CHALLENGE=$(json_str_field "challenge" "${CHALLENGE_FILE}" || true)
    RUN_ID=$(json_str_field "run_id" "${CHALLENGE_FILE}" || true)
    CLUSTER_ID=$(json_str_field "cluster_id" "${CHALLENGE_FILE}" || true)
    if [ "${SCHEMA_VER}" = "fault-challenge/v1" ] \
      && is_valid_challenge "${CHALLENGE}" \
      && is_valid_id "${RUN_ID}" \
      && is_valid_id "${CLUSTER_ID}"; then
      break
    fi
    SCHEMA_VER=""
    CHALLENGE=""
    RUN_ID=""
    CLUSTER_ID=""
  fi
  NOW_EPOCH=$(date -u +%s)
  if [ "${NOW_EPOCH}" -ge "${DEADLINE_EPOCH}" ]; then
    break
  fi
  sleep 0.2 2>/dev/null || sleep 1
done

if [ -z "${CHALLENGE}" ] || [ -z "${RUN_ID}" ] || [ -z "${CLUSTER_ID}" ]; then
  echo "ERROR: valid harness challenge not found at ${CHALLENGE_FILE} within ${CHALLENGE_WAIT_SECONDS}s; refusing to write receipt." >&2
  exit 1
fi

# Keep the timer and all ip calls in one interpreter. A failed command,
# unreadable observation or non-advancing clock must never produce a receipt.
python3 -I -B - "${CHALLENGE_FILE}" "${RECEIPT}" "${CHALLENGE}" "${RUN_ID}" "${CLUSTER_ID}" <<'PY'
import datetime
import json
import subprocess
import sys
import time
from pathlib import Path

challenge_file, receipt_file, challenge, run_id, cluster_id = sys.argv[1:]
prefix = "10.250.0.0/24"
address = "10.250.0.1/24"


def unique_fields(pairs):
    data = dict(pairs)
    if len(data) != len(pairs):
        raise ValueError("duplicate JSON field")
    return data


def ip(*args):
    return subprocess.run(
        ["ip", *args], check=True, stdout=subprocess.PIPE, text=True, timeout=2
    ).stdout


def observe(device, expected_state, expected_route):
    links = json.loads(ip("-j", "link", "show", "dev", device), object_pairs_hook=unique_fields)
    if (not isinstance(links, list) or len(links) != 1
            or not isinstance(links[0], dict) or links[0].get("ifname") != device):
        raise ValueError("missing or ambiguous link")
    flags = links[0].get("flags")
    if not isinstance(flags, list) or not flags or not all(isinstance(f, str) for f in flags):
        raise ValueError("missing or malformed link flags")
    state = "UP" if "UP" in flags else "DOWN"
    routes = json.loads(ip("-j", "-4", "route", "show", "exact", prefix), object_pairs_hook=unique_fields)
    if routes == []:
        route = "absent"
    else:
        if not isinstance(routes, list) or len(routes) != 1 or not isinstance(routes[0], dict):
            raise ValueError("ambiguous route for test prefix")
        record = routes[0]
        flags = record.get("flags", [])
        if (record.get("dst") != prefix or record.get("dev") != device
                or record.get("type", "unicast") != "unicast"
                or not isinstance(flags, list) or not all(isinstance(f, str) for f in flags)
                or "linkdown" in flags):
            raise ValueError("unexpected route for test prefix")
        route = "present:" + device
    if (state, route) != (expected_state, expected_route):
        raise ValueError(f"unexpected {device} transition: {state}, {route}")
    return state, route


def clock_ns():
    value = time.monotonic_ns()
    if type(value) is not int or not 0 <= value < 2**63:
        raise ValueError("invalid monotonic clock reading")
    return value


# Confirm the polled fields still belong to one valid challenge before
# creating either dummy interface.
request = json.loads(Path(challenge_file).read_text(encoding="utf-8"), object_pairs_hook=unique_fields)
if (request.get("schema_version") != "fault-challenge/v1" or request.get("challenge") != challenge
        or request.get("run_id") != run_id or request.get("cluster_id") != cluster_id):
    raise ValueError("challenge changed before measurement")

ip("link", "add", "fab0", "type", "dummy")
ip("link", "set", "fab0", "up")
ip("addr", "replace", address, "dev", "fab0")
before, route_before = observe("fab0", "UP", "present:fab0")

start_ns = clock_ns()
ip("link", "set", "fab0", "down")
fault, route_fault = observe("fab0", "DOWN", "absent")
ip("link", "add", "fab1", "type", "dummy")
ip("link", "set", "fab1", "up")
ip("addr", "replace", address, "dev", "fab1")
end_ns = clock_ns()
if end_ns <= start_ns:
    raise ValueError("monotonic clock did not advance")
recovered, route_recovered = observe("fab1", "UP", "present:fab1")

observed_at = datetime.datetime.now(datetime.timezone.utc)
receipt = {
    "schema_version": "measurement-receipt/v1",
    "source": "frr-fabric (quay.io/frrouting/frr:10.7.1 iproute2 link-down fault injection)",
    "as_of": observed_at.date().isoformat(),
    "observed_at_utc": observed_at.isoformat(timespec="microseconds").replace("+00:00", "Z"),
    "cluster_id": cluster_id,
    "run_id": run_id,
    "challenge": challenge,
    "evidence_class": "EMULATED-MEASURED",
    "measurement_scope": "observed_link_flap_command_duration_only",
    "fault_action": "ip link set fab0 down -> hot-swap fab1 up",
    "observed_state_before": before,
    "observed_state_fault": fault,
    "observed_state_recovered": recovered,
    "observed_route_before": route_before,
    "observed_route_fault": route_fault,
    "observed_route_recovered": route_recovered,
    "measurement_clock": "time.monotonic_ns",
    "observed_start_ns": start_ns,
    "observed_end_ns": end_ns,
    "observed_duration_seconds": (end_ns - start_ns) / 1_000_000_000,
}
path = Path(receipt_file)
path.parent.mkdir(parents=True, exist_ok=True)
tmp = path.with_name(f".{path.name}.{run_id}.tmp")
with tmp.open("x", encoding="utf-8") as output:
    json.dump(receipt, output, allow_nan=False, indent=2)
    output.write("\n")
tmp.replace(path)
PY
echo "Wrote J4 FRR fault receipt: ${RECEIPT}"
cat "${RECEIPT}"
if [ "${HOLD_SECONDS}" -gt 0 ]; then
  sleep "${HOLD_SECONDS}"
fi
