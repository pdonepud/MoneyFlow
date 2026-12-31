#!/bin/bash
# Entry points for the separate, unregistered acceptance template.
set -euo pipefail
umask 077
here=$(cd "$(dirname "$0")" && pwd -P)
if [[ "$1" == prepare ]]; then
  source "$here/prepare_report.sh"
  report_preparation bash "$0" prepare-checked
  exit
fi
source "$here/../production_runner.sh"
if [[ "$1" == prepare-checked ]]; then
  prep_checkpoint() { printf 'MF_PREP %s\n' "$1"; }
  prep_checkpoint event.ref
fi
[[ "$GITHUB_REPOSITORY" == pdonepud/MoneyFlow && "$GITHUB_EVENT_NAME" == workflow_dispatch &&
   "$GITHUB_REF" == refs/heads/feature/disposable-sealed-backup-acceptance &&
   "$GITHUB_SHA" == "$(git rev-parse HEAD)" ]]

inventory() {
  /usr/bin/docker ps -aq --no-trunc | LC_ALL=C sort | sed 's/^/container /' || return 1
  /usr/bin/docker volume ls -q | LC_ALL=C sort | sed 's/^/volume /' || return 1
  /usr/bin/docker network ls -q --no-trunc | LC_ALL=C sort | sed 's/^/network /' || return 1
}

populate() {
  local root=$1 code="$1/sealed/opt/moneyflow/scripts/database"
  /usr/bin/python3 -IB "$scripts/production_seal.py" "$root"
  install -m 0444 "$here/worker.py" "$code/acceptance_worker.py"
  printf '#!%s/sdk/bin/python -IB\n' "$root" > "$code/fixture-cli"
  cat "$here/fixture_cli.py" >> "$code/fixture-cli"
  chmod 0555 "$code/fixture-cli"
  install -m 0444 "$here/cli_probe.py" "$code/cli_probe.py"
  mkdir "$code/probe-bin"
  printf '#!%s/sdk/bin/python -IB\n' "$root" > "$code/probe-bin/docker"
  cat "$here/cli_observer.py" >> "$code/probe-bin/docker"
  chmod 0555 "$code/probe-bin/docker"
  install -m 0444 "$here/store.py" "$code/acceptance_store.py"
  touch "$root/sealed/broker/fixture.json" "$root/sealed/broker/store.sock"
}

cleanup_fixture_mounts() {
  local ids id
  ids=$(/usr/bin/docker ps -aq --no-trunc --filter "label=moneyflow.fixture=${MF_ROOT##*/}") || return 1
  while IFS= read -r id; do
    [[ -n "$id" ]] || continue
    [[ "$id" =~ ^[0-9a-f]{64}$ ]] && /usr/bin/docker rm -fv "$id" >/dev/null || return 1
  done <<< "$ids"
  if sudo -n test -e "$MF_ROOT/ipc/query.sock"; then
    sudo -n rm -- "$MF_ROOT/ipc/query.sock" || return 1
  fi
  if mountpoint -q "$MF_ROOT/fixture"; then
    [[ "$(findmnt -no FSTYPE --mountpoint "$MF_ROOT/fixture")" == tmpfs ]] || return 1
    sudo -n umount "$MF_ROOT/fixture" || return 1
  fi
}

case "$1" in
  prepare-checked)
    prep_checkpoint event.sha
    [[ "$EXPECTED_SHA" =~ ^[0-9a-f]{40}$ && "$EXPECTED_SHA" == "$GITHUB_SHA" ]]
    prep_checkpoint inventory.directory
    ACCEPTANCE_BASE=$(mktemp -d "$RUNNER_TEMP/mf-evidence.XXXXXXXX")
    echo "ACCEPTANCE_BASE=$ACCEPTANCE_BASE" >> "$GITHUB_ENV"
    prep_checkpoint inventory.docker
    inventory > "$ACCEPTANCE_BASE/inventory"
    prep_checkpoint host.capacity
    printf 'Kernel %s; vCPUs %s; ' "$(uname -r)" "$(nproc)"
    awk '/^MemAvailable:/{print "available memory", $2, $3}' /proc/meminfo
    df -B1 --output=avail "$RUNNER_TEMP"
    prepare_shared
    prep_checkpoint fixture.namespace
    readlink /proc/self/ns/net > "$MF_ROOT/control/host-net"
    mkdir -m 700 "$MF_ROOT/fixture"
    prep_checkpoint fixture.mount
    sudo -n mount -t tmpfs -o "noswap,nodev,nosuid,noexec,size=512m,mode=0700,uid=$(id -u),gid=$(id -g)" tmpfs "$MF_ROOT/fixture"
    prep_checkpoint fixture.noswap
    [[ ",$(findmnt -no OPTIONS --mountpoint "$MF_ROOT/fixture")," == *,noswap,* ]]
    prep_checkpoint fixture.image-ref
    auth=$(/usr/bin/python3 -IB -c 'import sys;sys.path.insert(0,sys.argv[1]);import recovery_target;print(recovery_target.AUTH)' "$scripts")
    prep_checkpoint fixture.image-pull
    /usr/bin/docker pull --platform linux/amd64 "$auth" >/dev/null
    ;;
  negatives)
    (cd "$scripts" && env -i PATH=/usr/bin:/bin HOME="$MF_ROOT/fixture" TMPDIR="$MF_ROOT/fixture" \
      MONEYFLOW_TEST_AGE_BIN="$MF_ROOT/tools/age" "$MF_ROOT/sdk/bin/python" -B -m unittest \
        test_production_boundary test_production_backup test_r2_backup) >/dev/null 2>&1
    probe=$(mktemp -d "$MF_ROOT/fixture/uid-probe.XXXXXXXX")
    sudo -n env "PARENT_NS=$(readlink /proc/self/ns/mnt)" /usr/bin/unshare --mount --pid --fork --kill-child \
      --net --propagation private /usr/bin/python3 -IB "$here/storage_probe.py" "$probe"
    rmdir -- "$probe"
    /usr/bin/python3 -IB "$here/faults.py" "$MF_ROOT"
    ;;
  success)
    /usr/bin/python3 -IB "$here/fixture.py" "$MF_ROOT"
    ;;
  witnesses)
    source_image=$(/usr/bin/python3 -IB -c 'import runpy,sys;print(runpy.run_path(sys.argv[1])["DIGEST"])' "$scripts/production_docker.py")
    /usr/bin/python3 -IB "$here/fixture.py" "$MF_ROOT" signer-witness
    cid=$(/usr/bin/docker create --pull=never --network none --log-driver none \
      --volume /witness --label "moneyflow.backup=${MF_ROOT##*/}" --entrypoint /bin/true "$source_image")
    [[ "$cid" =~ ^[0-9a-f]{64}$ && "$(/usr/bin/docker inspect --format '{{.State.Status}}' "$cid")" == created ]]
    echo 'Verified private key, container and volume cleanup witnesses'
    ;;
  cleanup)
    [[ "$ACCEPTANCE_BASE" =~ /mf-evidence\.[A-Za-z0-9]{8}$ && "$(realpath "$ACCEPTANCE_BASE")" == "$ACCEPTANCE_BASE" &&
       "$(dirname "$ACCEPTANCE_BASE")" == "$RUNNER_TEMP" ]]
    if [[ -n ${MF_ROOT:-} ]]; then
      [[ "$MF_ROOT" =~ /moneyflow-prod\.[A-Za-z0-9]{8}$ && "$(realpath -m "$MF_ROOT")" == "$MF_ROOT" &&
         "$(dirname "$MF_ROOT")" == "$RUNNER_TEMP" ]]
      cleanup
      volumes=$(/usr/bin/docker volume ls -q --filter "label=moneyflow.fixture=${MF_ROOT##*/}")
      while IFS= read -r volume; do
        [[ -n "$volume" ]] || continue
        [[ "$volume" =~ ^supabase_db_moneyflow-recovery-[a-f0-9]{12}$ ]]
        /usr/bin/docker volume rm "$volume" >/dev/null
      done <<< "$volumes"
      [[ ! -e "$MF_ROOT" ]]
    fi
    inventory > "$ACCEPTANCE_BASE/after"
    cmp -s "$ACCEPTANCE_BASE/inventory" "$ACCEPTANCE_BASE/after"
    rm -- "$ACCEPTANCE_BASE"/{after,inventory}
    rmdir -- "$ACCEPTANCE_BASE"
    echo 'Verified workspace removal and exact container, volume and network inventory parity'
    ;;
  *) exit 2 ;;
esac
test ! -s "$GITHUB_OUTPUT" && test ! -s "$GITHUB_STEP_SUMMARY"
