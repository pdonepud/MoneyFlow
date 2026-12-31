#!/bin/bash
# The hosted runner shell is the trusted initial GitHub secret handoff.
set +x
set -euo pipefail
umask 077
ulimit -c 0
run_phase() {
local phase=$1 namespace=$2
case "$phase" in
  policy) names=(MF_POLICY_B64) ;;
  sign) names=() ;;
  signer) names=(MF_SIGNER_B64 MF_POLICY_B64) ;;
  export) names=(SUPABASE_ACCESS_TOKEN SUPABASE_DB_PASSWORD) ;;
  upload) names=(MF_R2_ACCOUNT MF_WRITER_ID MF_WRITER_SECRET MF_READER_ID MF_READER_SECRET) ;;
  *) exit 2 ;;
esac
# Only builtins before stripping the exported handoff. No secret is passed to
# sudo, systemd, the namespace builder, the journal, or Docker configuration.
values=()
for name in "${names[@]}"; do
  value=${!name}
  [[ -n "$value" && ${#value} -le 32768 ]]
  values+=("$value")
  unset "$name" value
done
root=$MF_ROOT
[[ "$root" =~ ^/[a-zA-Z0-9_./-]+/moneyflow-prod\.[A-Za-z0-9]{8}$ &&
   "$(realpath "$root")" == "$root" && "$(dirname "$root")" == "$RUNNER_TEMP" ]]
namespace=$(realpath -e "$namespace")
unit=${root##*/}
source "${BASH_SOURCE[0]%/*}/production_lifecycle.sh"
start() {
  local mode=$1
  exec sudo -n /usr/bin/systemd-run --quiet --wait --collect --unit="$unit-$mode" \
    -p RuntimeMaxSec=900 -p TimeoutStopSec=10 -p KillMode=control-group \
    -p LimitCORE=0 -p TasksMax=96 -p MemoryMax=1536M -p MemorySwapMax=0 \
    -p StandardInput=null -p StandardOutput=null -p StandardError=null \
    --setenv="MF_PARENT_NET_NS=$netns" --setenv="MF_PARENT_MOUNT_NS=$mnt" --setenv="MF_PARENT_PID_NS=$pidns" \
    /usr/bin/unshare --mount --pid --fork --kill-child --ipc --propagation private \
    /usr/bin/python3 -IB "$namespace" "$root" "$mode"
}
stop_units() {
  local failed=0
  stop_verified_unit "$unit-$cleanup_phase.service" || failed=1
  if [[ "$cleanup_phase" == export ]]; then
    stop_verified_unit "$unit-broker.service" || failed=1
  fi
  phase_users_idle || failed=1
  [[ "$failed" == 0 ]]
}
local input='' receipt='' writer='' result=''
cleanup_phase=$phase
end_phase() {
  local status=$?
  if [[ -n $input ]]; then exec {input}>&-; fi
  if [[ -n $writer ]]; then exec {writer}>&-; fi
  if [[ -n $receipt ]]; then exec {receipt}>&-; fi
  stop_units || status=1
  if ((status)); then
    stop_verified_unit "$unit-signer.service" && stop_verified_unit "$unit-sign.service" &&
      phase_users_idle signer && discard_vault "$root" || status=1
  fi
  exit "$status"
}
trap end_phase EXIT
trap 'exit 1' INT TERM HUP
suppressed_cores
case "$phase" in
  policy) ;;
  signer) test -f "$root/control/policy.ok" ;;
  export) test -f "$root/control/signer.ok" ;;
  sign)
    IFS= read -r commitment < "$root/control/export.ok"
    [[ "$commitment" =~ ^[0-9a-f]{64}$ ]]
    values=("$commitment")
    ;;
  upload) test -f "$root/control/sign.ok" ;;
esac
phase_users_idle
if [[ "$phase" == sign || "$phase" == upload ]]; then
  stop_verified_unit "$unit-broker.service"
  no_dump_containers "$unit"
fi
mkdir -m 700 -- "$root/control/$phase.used"
mnt=$(readlink /proc/self/ns/mnt)
pidns=$(readlink /proc/self/ns/pid)
netns=$(readlink /proc/self/ns/net)
if [[ "$phase" == export ]]; then
  start broker &
  broker_pid=$!
  for ((i=0; i<120; i++)); do
    sudo -n test -S "$root/ipc/dump.sock" && break
    kill -0 "$broker_pid" 2>/dev/null || exit 1
    sleep 1
  done
  sudo -n test -S "$root/ipc/dump.sock"
fi
start "$phase" &
service=$!
exec {input}<>"$root/control/$phase.credentials"
exec {receipt}<>"$root/control/$phase.ready"
ready=''
for ((i=0; i<120; i++)); do
  if IFS= read -r -t 1 -u "$receipt" ready; then break; fi
  kill -0 "$service" 2>/dev/null || exit 1
done
[[ "$ready" == READY ]]
# The child has opened its reader. Keep only a writing endpoint during
# release, so a dead worker produces EPIPE even for a multi-page handoff.
exec {writer}>"$root/control/$phase.credentials"
exec {input}>&-
input=''
# Close both endpoints in the gate subprocess before it starts external checks.
( exec {writer}>&- {receipt}>&-; suppressed_cores )
if ((${#values[@]})); then printf '%s\0' "${values[@]}" >&"$writer"; fi
unset values
exec {writer}>&-
writer=''
wait "$service"
case "$phase" in
  export|sign|upload) IFS= read -r -t 2 -u "$receipt" result ;;
esac
exec {receipt}>&-
receipt=''
if [[ "$phase" == export ]]; then
  for ((i=0; i<10; i++)); do
    kill -0 "$broker_pid" 2>/dev/null || break
    sleep 1
  done
  if kill -0 "$broker_pid" 2>/dev/null; then exit 1; fi
  wait "$broker_pid"
fi
stop_units
case "$phase" in
  export)
    no_dump_containers "$unit"
    [[ "$result" =~ ^EXPORTED[[:space:]]([0-9a-f]{64})$ ]]
    commitment=${BASH_REMATCH[1]}
    freeze_volume "$root/outbox"
    ;;
  sign)
    [[ "$result" =~ ^SIGNED[[:space:]][0-9a-f]{64}$ ]]
    freeze_volume "$root/attestation"
    discard_vault "$root" required
    printf '%s\n' "$result"
    ;;
  upload)
    [[ "$result" =~ ^PUBLISHED[[:space:]](completed/[0-9a-f]{32})[[:space:]]([0-9a-f]{64})$ ]]
    printf 'Verified backup %s %s\n' "${BASH_REMATCH[1]}" "${BASH_REMATCH[2]}"
    ;;
esac
printf 'Verified isolated %s phase\n' "$phase"
if [[ "$phase" == export ]]; then
  printf '%s\n' "$commitment" > "$root/control/export.ok"
else
  : > "$root/control/$phase.ok"
fi
trap - EXIT INT TERM HUP
}

if [[ "${BASH_SOURCE[0]}" == "$0" ]]; then
  run_phase "$1" "${BASH_SOURCE[0]%/*}/production_namespace.py"
fi
