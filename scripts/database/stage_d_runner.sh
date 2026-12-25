#!/usr/bin/env bash
set -euo pipefail
umask 077
ulimit -c 0
scripts=$(cd "$(dirname "$0")" && pwd -P)
branch=feature/disposable-production-backup-acceptance

checkpoint() {
  if [[ "$phase" == prepare ]]; then printf 'STAGE_D %s %s\n' "$1" "$2" >&3; fi
}

inventory() {
  checkpoint BEGIN inventory.containers
  docker ps -aq --no-trunc | sort || return $?
  checkpoint PASS inventory.containers
  checkpoint BEGIN inventory.volumes
  docker volume ls -q | sort || return $?
  checkpoint PASS inventory.volumes
  checkpoint BEGIN inventory.networks
  docker network ls -q --no-trunc | sort || return $?
  checkpoint PASS inventory.networks
}

phase=$1
case "$phase" in
  prepare)
    # Only fixed checkpoint labels reach the job log during preparation.
    exec 3>&2 >/dev/null 2>&1
    checkpoint BEGIN github.event-ref
    [[ "$GITHUB_REF" == "refs/heads/$branch" && "$GITHUB_EVENT_NAME" == workflow_dispatch ]]
    checkpoint PASS github.event-ref
    # The pinned adapter changes the allowed ref and routes Python operations
    # to the private Noble runtime. GitHub supplies the actual event and SHA.
    checkpoint BEGIN adapter.runner-hash
    [[ "$(git hash-object "$scripts/production_runner.sh")" == b554e9149d977be5b13238b4199fe5867e8a12ee ]]
    checkpoint PASS adapter.runner-hash
    checkpoint BEGIN adapter.installer-hash
    [[ "$(git hash-object "$scripts/ci_linux_tools.sh")" == 35501d228c12550060366e665fac5f1b9306a560 ]]
    checkpoint PASS adapter.installer-hash
    checkpoint BEGIN adapter.prepare-copies
    adapter=$(mktemp -d "$RUNNER_TEMP/stage-d-adapter.XXXXXXXX")
    trap 'rm -rf -- "$adapter"' EXIT
    cp -- "$scripts"/{production_docker.py,production-requirements.txt} "$adapter/"
    cp -- "$scripts"/{stage_d_python.sh,stage_d_python.lock,stage_d_verify_python.py} "$adapter/"
    awk -v source=installer -f "$scripts/stage_d_checkpoints.awk" "$scripts/ci_linux_tools.sh" > "$adapter/ci_linux_tools.sh"
    sed "s|== refs/heads/main|== refs/heads/$branch|" "$scripts/production_runner.sh" |
      awk -v source=runner -f "$scripts/stage_d_checkpoints.awk" > "$adapter/runner.sh"
    checkpoint PASS adapter.prepare-copies
    checkpoint BEGIN adapter.bootstrap
    bash "$adapter/runner.sh" prepare
    checkpoint PASS adapter.bootstrap
    # GITHUB_ENV is available to subsequent steps. Read only our just-written path.
    checkpoint BEGIN harness.private-root
    root=$(sed -n 's/^MF_ROOT=//p' "$GITHUB_ENV")
    [[ -d "$root/ram" && "$(dirname "$root")" == "$RUNNER_TEMP" ]]
    checkpoint PASS harness.private-root
    checkpoint BEGIN harness.tmpfs-type
    [[ "$(findmnt -n -o FSTYPE --mountpoint "$root/ram")" == tmpfs ]]
    checkpoint PASS harness.tmpfs-type
    checkpoint BEGIN harness.tmpfs-noswap
    [[ ",$(findmnt -n -o OPTIONS --mountpoint "$root/ram")," == *,noswap,* ]]
    checkpoint PASS harness.tmpfs-noswap
    checkpoint BEGIN harness.swap-disabled
    [[ "$(wc -l < /proc/swaps)" == 1 ]]
    checkpoint PASS harness.swap-disabled
    for dir in . ram ram/home ram/work ram/scratch ram/objects; do
      d="$root/$dir"
      checkpoint BEGIN "permissions.$dir"
      [[ "$(stat -c '%a:%u' "$d")" == "700:$(id -u)" ]]
      checkpoint PASS "permissions.$dir"
    done
    checkpoint BEGIN inventory.baseline
    inventory > "$root/docker-before"
    checkpoint PASS inventory.baseline
    checkpoint BEGIN harness.empty-output
    test ! -s "$GITHUB_OUTPUT"
    checkpoint PASS harness.empty-output
    checkpoint BEGIN harness.empty-summary
    test ! -s "$GITHUB_STEP_SUMMARY"
    checkpoint PASS harness.empty-summary
    ;;
  exercise)
    cd "$scripts"
    env -i HOME="$MF_ROOT/ram/home" TMPDIR="$MF_ROOT/ram/scratch" PATH=/usr/bin:/bin \
      MONEYFLOW_TEST_AGE_BIN="$MF_ROOT/tools/age" "$MF_ROOT/sdk/bin/python" -B -m unittest \
      test_production_backup test_backup_recovery.ArchiveTests.test_failed_export_cleans_plaintext_and_publishes_nothing \
      test_r2_backup >"$MF_ROOT/ram/unit-log" 2>&1 || { echo 'Offline negative-path tests failed'; exit 1; }
    grep -qx OK "$MF_ROOT/ram/unit-log"
    rm -- "$MF_ROOT/ram/unit-log"
    env -i PATH=/usr/bin:/bin TMPDIR="$MF_ROOT/ram/scratch" HOME="$MF_ROOT/ram/home" \
      MF_ROOT="$MF_ROOT" GITHUB_RUN_ID="$GITHUB_RUN_ID" GITHUB_RUN_ATTEMPT="$GITHUB_RUN_ATTEMPT" \
      "$MF_ROOT/sdk/bin/python" -EsB stage_d_producer.py
    test ! -s "$GITHUB_OUTPUT" && test ! -s "$GITHUB_STEP_SUMMARY"
    ;;
  witnesses)
    ref=$("$MF_ROOT/sdk/bin/python" -IB -c 'import runpy,sys; print(runpy.run_path(sys.argv[1])["DIGEST"])' "$scripts/production_docker.py")
    mkdir "$MF_ROOT/ram/witness"
    ssh-keygen -q -t ed25519 -N '' -f "$MF_ROOT/ram/witness/disposable"
    printf '%s\n' 'SELECT 42;' > "$MF_ROOT/ram/witness/synthetic.sql"
    docker create --pull=never --network none --log-driver none --volume /stage-d \
      --label "moneyflow.backup=$(basename "$MF_ROOT")" --entrypoint /bin/true "$ref" > "$MF_ROOT/ram/witness/cid"
    test ! -s "$GITHUB_OUTPUT" && test ! -s "$GITHUB_STEP_SUMMARY"
    ;;
  cleanup)
    before=''
    if [[ -f "$MF_ROOT/docker-before" ]]; then before=$(sha256sum < "$MF_ROOT/docker-before"); fi
    bash "$scripts/production_runner.sh" cleanup
    [[ ! -e "$MF_ROOT" ]]
    if [[ -n "$before" ]]; then
      [[ "$(inventory | sha256sum)" == "$before" ]]
      echo 'Verified Docker inventory matches prepared baseline'
    fi
    test ! -s "$GITHUB_OUTPUT" && test ! -s "$GITHUB_STEP_SUMMARY"
    echo 'Verified private workspace removal'
    ;;
  *) exit 2 ;;
esac
