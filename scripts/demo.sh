#!/usr/bin/env bash
# The default scenario, end to end, against the 500-device lab.
# Exits non-zero if any step does not end the way it should.
set -euo pipefail
cd "$(dirname "$0")/.."

run_net_rollout() { docker compose run --rm -T -e NET_ROLLOUT_AUDIT_STDOUT=0 tools net_rollout "$@" 2>&1 | grep -v ' Container '; }
step() { printf '\n\033[1m== %s\033[0m\n' "$*"; }

docker compose up -d --build --wait mongo lab >/dev/null
docker compose exec -T mongo mongosh --quiet net_rollout --eval 'db.dropDatabase()' >/dev/null
docker compose restart lab >/dev/null   # fresh devices and fresh faults
sleep 3

step "1. Seed the source of truth (500 devices, new edge policy)"
run_net_rollout seed --lab-host lab

step "2. Pre-flight and plan: change nothing"
run_net_rollout plan edge-prefixes-v2 | tail -3

step "3. Apply. dev-341 will drop its SSH session halfway through."
set +e
output=$(run_net_rollout apply edge-prefixes-v2)
exit_code=$?
set -e
echo "$output" | tail -7
[[ $exit_code -ne 0 ]] && grep -q "status HALTED" <<<"$output" && grep -q "dev-341.*ROLLED_BACK" <<<"$output" \
  || { echo "expected a halt with dev-341 rolled back"; exit 1; }
run_id=$(grep -m1 -o 'run-[0-9-]*-[0-9a-f]*' <<<"$output")

step "4. What happened to dev-341, from the audit trail"
run_net_rollout events "$run_id" --device dev-341 | python3 scripts/show_transitions.py

step "5. An engineer has looked. Resume, and retry the failed device."
run_net_rollout resume "$run_id" --retry-failed | tail -3

step "6. Apply again: idempotent, nothing to change"
run_net_rollout apply edge-prefixes-v2 | tail -2

echo; echo "demo passed"
