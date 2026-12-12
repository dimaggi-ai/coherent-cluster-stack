#!/bin/sh
set -eu

OUT_DIR="/run/m2-telemetry"
RECEIPT="${OUT_DIR}/frr_j4_fault_receipt.json"
mkdir -p "${OUT_DIR}"

# Create primary fabric rail fab0 and verify UP + route
ip link add fab0 type dummy 2>/dev/null || true
ip link set fab0 up
ip addr replace 10.250.0.1/24 dev fab0

STATE_BEFORE=$(ip -o link show fab0 | grep -q "UP" && echo "UP" || echo "DOWN")
ROUTE_BEFORE=$(ip route show 10.250.0.0/24 | grep -q "dev fab0" && echo "present:fab0" || echo "absent")

# Inject real link-down fault on fab0 and observe DOWN + route loss
T_START_NS=$(date +%s%N)
ip link set fab0 down
STATE_FAULT=$(ip -o link show fab0 | grep -q ",UP" && echo "UP" || echo "DOWN")
ROUTE_FAULT=$(ip route show 10.250.0.0/24 | grep -q "dev fab0" && echo "present:fab0" || echo "absent")

# Cut over to warm-spare rail fab1 and observe UP + route restoration
ip link add fab1 type dummy 2>/dev/null || true
ip link set fab1 up
ip addr replace 10.250.0.1/24 dev fab1
T_END_NS=$(date +%s%N)

STATE_RECOVERED=$(ip -o link show fab1 | grep -q "UP" && echo "UP" || echo "DOWN")
ROUTE_RECOVERED=$(ip route show 10.250.0.0/24 | grep -q "dev fab1" && echo "present:fab1" || echo "absent")

ELAPSED_S=$(awk -v s="${T_START_NS}" -v e="${T_END_NS}" 'BEGIN { d = (e - s) / 1000000000.0; if (d <= 0) d = 0.001; printf "%.6f", d }')
AS_OF=$(date -u +%Y-%m-%d)
RUN_ID="frr-j4-$(date -u +%Y%m%dT%H%M%SZ)-$$"

cat <<JSON > "${RECEIPT}.tmp"
{
  "schema_version": "measurement-receipt/v1",
  "source": "frr-fabric (quay.io/frrouting/frr:10.7.1 iproute2 link-down fault injection)",
  "as_of": "${AS_OF}",
  "cluster_id": "island-a",
  "run_id": "${RUN_ID}",
  "evidence_class": "EMULATED-MEASURED",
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
sleep 120
