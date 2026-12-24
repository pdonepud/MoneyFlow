#!/usr/bin/env bash
set -euo pipefail
umask 077
ulimit -c 0
scripts=$(cd "$(dirname "$0")" && pwd -P)
branch=feature/disposable-production-backup-acceptance

inventory() {
  docker ps -aq --no-trunc | sort
  docker volume ls -q | sort
  docker network ls -q --no-trunc | sort
}

case "$1" in
  prepare)
    [[ "$GITHUB_REF" == "refs/heads/$branch" && "$GITHUB_EVENT_NAME" == workflow_dispatch ]]
    # Exercise the reviewed bootstrap with only its literal allowed test ref changed.
    # Never override GitHub's event/ref context or patch tool or permission checks.
    [[ "$(git hash-object "$scripts/production_runner.sh")" == b554e9149d977be5b13238b4199fe5867e8a12ee ]]
    adapter=$(mktemp -d "$RUNNER_TEMP/stage-d-adapter.XXXXXXXX")
    trap 'rm -rf -- "$adapter"' EXIT
    cp -- "$scripts"/{ci_linux_tools.sh,production_docker.py,production-requirements.txt} "$adapter/"
    sed "s|== refs/heads/main|== refs/heads/$branch|" "$scripts/production_runner.sh" > "$adapter/runner.sh"
    bash "$adapter/runner.sh" prepare
    # GITHUB_ENV is available to subsequent steps. Read only our just-written path.
    root=$(sed -n 's/^MF_ROOT=//p' "$GITHUB_ENV")
    [[ -d "$root/ram" && "$(dirname "$root")" == "$RUNNER_TEMP" ]]
    [[ "$(findmnt -n -o FSTYPE --mountpoint "$root/ram")" == tmpfs ]]
    [[ ",$(findmnt -n -o OPTIONS --mountpoint "$root/ram")," == *,noswap,* ]]
    [[ "$(wc -l < /proc/swaps)" == 1 ]]
    for d in "$root" "$root/ram" "$root/ram"/{home,work,scratch,objects}; do
      [[ "$(stat -c '%a:%u' "$d")" == "700:$(id -u)" ]]
    done
    inventory > "$root/docker-before"
    test ! -s "$GITHUB_OUTPUT" && test ! -s "$GITHUB_STEP_SUMMARY"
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
    ref=$(/usr/bin/python3 -IB -c 'import runpy,sys; print(runpy.run_path(sys.argv[1])["DIGEST"])' "$scripts/production_docker.py")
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
