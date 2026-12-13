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

now_ns() {
  val=$(date +%s%N 2>/dev/null || true)
  case "${val}" in
    ""|*[!0-9]*)
      echo "$(date -u +%s)000000000"
      ;;
    *)
      echo "${val}"
      ;;
  esac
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

# Create primary fabric rail fab0 and verify UP + route
ip link add fab0 type dummy 2>/dev/null || true
ip link set fab0 up
ip addr replace 10.250.0.1/24 dev fab0

STATE_BEFORE=$(ip -o link show fab0 | grep -q "UP" && echo "UP" || echo "DOWN")
ROUTE_BEFORE=$(ip route show 10.250.0.0/24 | grep -q "dev fab0" && echo "present:fab0" || echo "absent")

# Inject real link-down fault on fab0 and observe DOWN + route loss
T_START_NS=$(now_ns)
ip link set fab0 down
STATE_FAULT=$(ip -o link show fab0 | grep -q ",UP" && echo "UP" || echo "DOWN")
ROUTE_FAULT=$(ip route show 10.250.0.0/24 | grep -q "dev fab0" && echo "present:fab0" || echo "absent")

# Cut over to warm-spare rail fab1 and observe UP + route restoration
ip link add fab1 type dummy 2>/dev/null || true
ip link set fab1 up
ip addr replace 10.250.0.1/24 dev fab1
T_END_NS=$(now_ns)

STATE_RECOVERED=$(ip -o link show fab1 | grep -q "UP" && echo "UP" || echo "DOWN")
ROUTE_RECOVERED=$(ip route show 10.250.0.0/24 | grep -q "dev fab1" && echo "present:fab1" || echo "absent")

ELAPSED_S=$(awk -v s="${T_START_NS}" -v e="${T_END_NS}" 'BEGIN { d = (e - s) / 1000000000.0; if (d <= 0) d = 0.001; printf "%.6f", d }')
OBSERVED_AT_UTC=$(date -u +%Y-%m-%dT%H:%M:%SZ)
AS_OF=$(printf '%s' "${OBSERVED_AT_UTC}" | cut -c1-10)

RECEIPT_DIR=$(dirname "${RECEIPT}")
mkdir -p "${RECEIPT_DIR}"

cat <<JSON > "${RECEIPT}.tmp"
{
  "schema_version": "measurement-receipt/v1",
  "source": "frr-fabric (quay.io/frrouting/frr:10.7.1 iproute2 link-down fault injection)",
  "as_of": "${AS_OF}",
  "observed_at_utc": "${OBSERVED_AT_UTC}",
  "cluster_id": "${CLUSTER_ID}",
  "run_id": "${RUN_ID}",
  "challenge": "${CHALLENGE}",
  "evidence_class": "EMULATED-MEASURED",
  "measurement_scope": "observed_link_flap_command_duration_only",
  "fault_action": "ip link set fab0 down -> hot-swap fab1 up",
  "observed_state_before": "${STATE_BEFORE}",
  "observed_state_fault": "${STATE_FAULT}",
  "observed_state_recovered": "${STATE_RECOVERED}",
  "observed_route_before": "${ROUTE_BEFORE}",
  "observed_route_fault": "${ROUTE_FAULT}",
  "observed_route_recovered": "${ROUTE_RECOVERED}",
  "observed_duration_seconds": ${ELAPSED_S}
}
JSON
mv "${RECEIPT}.tmp" "${RECEIPT}"
echo "Wrote J4 FRR fault receipt: ${RECEIPT}"
cat "${RECEIPT}"
if [ "${HOLD_SECONDS}" -gt 0 ]; then
  sleep "${HOLD_SECONDS}"
fi
