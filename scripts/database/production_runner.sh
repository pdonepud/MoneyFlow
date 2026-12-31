#!/usr/bin/env bash
# Only run on a disposable GitHub-hosted Ubuntu 24.04 x64 VM.
set -euo pipefail
umask 077
ulimit -c 0
unset DOCKER_CONTEXT DOCKER_TLS_VERIFY DOCKER_CERT_PATH
export DOCKER_HOST=unix:///var/run/docker.sock
scripts=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)

source "$scripts/production_lifecycle.sh"

cleanup_fixture_mounts() { :; }

cleanup() {
  [[ -n "${MF_ROOT:-}" ]] || return 0
  [[ "$(realpath -m -- "$MF_ROOT")" == "$MF_ROOT" &&
     "$(dirname "$MF_ROOT")" == "$RUNNER_TEMP" &&
     "$(basename "$MF_ROOT")" =~ ^moneyflow-prod\.[a-zA-Z0-9]{8}$ ]] || return 1
  local failed=0 signer_failed=0 ids phase
  for phase in signer sign; do
    stop_verified_unit "${MF_ROOT##*/}-$phase.service" || signer_failed=1
  done
  if [[ "$signer_failed" == 0 ]] && phase_users_idle signer; then
    discard_vault "$MF_ROOT" || failed=1
  else
    failed=1
  fi
  for phase in policy export upload broker; do
    stop_verified_unit "${MF_ROOT##*/}-$phase.service" || failed=1
  done
  phase_users_idle || failed=1
  # Logs and identifiers from Docker are never forwarded to the workflow log.
  if ids=$(/usr/bin/docker ps -aq --no-trunc --filter "label=moneyflow.backup=$(basename "$MF_ROOT")"); then
    while read -r id; do
      [[ -n "$id" ]] || continue
      [[ "$id" =~ ^[0-9a-f]{64}$ ]] && /usr/bin/docker rm -fv "$id" >/dev/null || failed=1
    done <<< "$ids"
    ids=$(/usr/bin/docker ps -aq --no-trunc --filter "label=moneyflow.backup=$(basename "$MF_ROOT")") || failed=1
    [[ -z "$ids" ]] || failed=1
  else
    failed=1
  fi
  [[ "$failed" == 0 ]] || return 1
  cleanup_fixture_mounts || return 1
  local volume
  for volume in outbox attestation; do
    if mountpoint -q "$MF_ROOT/$volume"; then
      [[ "$(findmnt -no FSTYPE --mountpoint "$MF_ROOT/$volume")" == tmpfs ]] || return 1
      sudo -n umount "$MF_ROOT/$volume" || return 1
    fi
  done
  if mountpoint -q "$MF_ROOT/ram"; then
    [[ "$(findmnt -n -o FSTYPE --mountpoint "$MF_ROOT/ram")" == tmpfs ]] || return 1
    sudo umount "$MF_ROOT/ram" || return 1
  fi
  if mountpoint -q "$MF_ROOT/sealed"; then
    [[ "$(findmnt -n -o FSTYPE --mountpoint "$MF_ROOT/sealed")" == tmpfs ]] || return 1
    sudo -n umount "$MF_ROOT/sealed" || return 1
  fi
  if sudo -n test -d "$MF_ROOT/ipc"; then sudo -n rm -f -- "$MF_ROOT/ipc/dump.sock"; fi
  if [[ -d "$MF_ROOT/ipc" ]]; then sudo -n rmdir -- "$MF_ROOT/ipc" || return 1; fi
  if sudo -n test -d "/run/${MF_ROOT##*/}"; then
    sudo -n rm -f -- "/run/${MF_ROOT##*/}/seal.sha256" "/run/${MF_ROOT##*/}/docker.sha256"
    sudo -n rmdir -- "/run/${MF_ROOT##*/}" || return 1
  fi
  rm -rf --one-file-system -- "$MF_ROOT"
  [[ ! -e "$MF_ROOT" && "$failed" == 0 ]]
}

# Verify exact executable bytes against pinned AMD64 distribution packages.
check_package() {
  local url=$1 hash=$2 binary=$3
  curl --proto '=https' --tlsv1.2 -fsSL --retry 3 "$url" -o package.deb
  echo "$hash  package.deb" | sha256sum --check --status
  dpkg-deb --fsys-tarfile package.deb | tar -xOf - "./usr/bin/$binary" > reference
  cmp -s reference "/usr/bin/$binary"
  printf 'Verified %s SHA-256 ' "$binary"
  sha256sum < reference | cut -d' ' -f1
  if [[ "$binary" == docker ]]; then sha256sum < reference | cut -d' ' -f1 > "$MF_ROOT/tools/docker.sha256"; fi
  rm -- reference package.deb
}

prepare() {
  [[ "$(git rev-parse HEAD)" == "$GITHUB_SHA" && "$GITHUB_REF" == refs/heads/main &&
     "$GITHUB_EVENT_NAME" == workflow_dispatch && "$GITHUB_REPOSITORY" == pdonepud/MoneyFlow ]]
  prepare_shared
}

prepare_shared() {
  prep_checkpoint host.identity
  [[ "$MF_RUNNER_CLASS" == github-hosted && "$RUNNER_OS/$RUNNER_ARCH" == Linux/X64 ]]
  prep_checkpoint host.ubuntu
  grep -qx 'VERSION_ID="24.04"' /etc/os-release
  prep_checkpoint host.debug-architecture
  [[ -z "${RUNNER_DEBUG:-}" && "$(uname -m)" == x86_64 ]]
  prep_checkpoint host.temp-path
  [[ "$(realpath "$RUNNER_TEMP")" == "$RUNNER_TEMP" ]]
  prep_checkpoint docker.socket
  [[ -S /var/run/docker.sock ]]
  prep_checkpoint host.phase-users
  phase_users_idle
  suppressed_cores
  prep_checkpoint workspace.create
  MF_ROOT=$(mktemp -d "$RUNNER_TEMP/moneyflow-prod.XXXXXXXX")
  trap 'cleanup' EXIT
  trap 'exit 1' INT TERM
  echo "MF_ROOT=$MF_ROOT" >> "$GITHUB_ENV"
  mkdir -m 700 "$MF_ROOT"/{ram,tools,bin}
  prep_checkpoint swap.disable
  sudo swapoff -a
  prep_checkpoint swap.inventory
  [[ "$(wc -l < /proc/swaps)" -eq 1 ]]
  prep_checkpoint tmpfs.mount
  sudo mount -t tmpfs -o "noswap,nodev,nosuid,noexec,size=2048m,mode=0700,uid=$(id -u),gid=$(id -g)" tmpfs "$MF_ROOT/ram"
  prep_checkpoint tmpfs.type
  [[ "$(findmnt -n -o FSTYPE --mountpoint "$MF_ROOT/ram")" == tmpfs ]]
  prep_checkpoint tmpfs.owner-mode
  [[ "$(stat -c '%a:%u' "$MF_ROOT/ram")" == "700:$(id -u)" ]]
  prep_checkpoint tmpfs.noswap
  [[ ",$(findmnt -no OPTIONS --mountpoint "$MF_ROOT/ram")," == *,noswap,* ]]
  prep_checkpoint workspace.layout
  mkdir -m 700 -p "$MF_ROOT"/ram/{home,upload-home,scratch,objects,work/supabase}
  cd "$MF_ROOT/tools"
  local ubuntu=https://snapshot.ubuntu.com/ubuntu/20261223T000000Z/pool/main
  local docker=https://download.docker.com/linux/ubuntu/dists/noble/pool/stable/amd64
  prep_checkpoint tool.ssh-keygen
  check_package "$ubuntu/o/openssh/openssh-client_9.6p1-3ubuntu13.20_amd64.deb" 5fb4429e9eff60a5b4ddb68ccf0c46ee67066b445794ede5fe181e64c4a8b795 ssh-keygen
  prep_checkpoint tool.docker-cli
  check_package "$docker/docker-ce-cli_28.0.4-1~ubuntu.24.04~noble_amd64.deb" b1069d84a0b4d9ecb196df7890e0aa872a738c227403507d0e9cb5aa7ce1568f docker
  prep_checkpoint tool.dockerd
  check_package "$docker/docker-ce_28.0.4-1~ubuntu.24.04~noble_amd64.deb" fd13d5ecb1e6019ed7ecb6c10b9df67e21ccac7c99906fc95111e8c43e9f2113 dockerd
  local daemon listeners
  prep_checkpoint docker.daemon-pid
  daemon=$(systemctl show -p MainPID --value docker.service)
  [[ "$daemon" =~ ^[1-9][0-9]*$ ]]
  prep_checkpoint docker.live-binary
  sudo -n cmp -s "/proc/$daemon/exe" /usr/bin/dockerd
  prep_checkpoint docker.listeners
  listeners=$(sudo -n ss -H -lntp)
  [[ "$listeners" != *'"dockerd"'* ]]
  prep_checkpoint docker.version
  [[ "$(/usr/bin/docker version --format '{{.Client.Version}}/{{.Server.Version}}/{{.Server.Os}}')" == 28.0.4/28.0.4/linux ]]
  prep_checkpoint tool.supabase-age
  HOME="$MF_ROOT/ram/home" bash "$scripts/ci_linux_tools.sh"
  prep_checkpoint tool.python
  bash "$scripts/production_python.sh" "$MF_ROOT"
  prep_checkpoint image.reference
  local ref
  ref=$("$MF_ROOT/sdk/bin/python" -IB -c 'import runpy,sys; print(runpy.run_path(sys.argv[1])["DIGEST"])' "$scripts/production_docker.py")
  prep_checkpoint image.pull
  /usr/bin/docker pull --platform linux/amd64 "$ref"
  prep_checkpoint image.platform
  [[ "$(/usr/bin/docker image inspect --format '{{.Os}}/{{.Architecture}}' "$ref")" == linux/amd64 ]]
  cd "$GITHUB_WORKSPACE"
  prep_checkpoint runtime.seal
  seal
  trap - EXIT INT TERM
}

seal() {
  local root=$MF_ROOT unit=${MF_ROOT##*/} phase
  [[ ! -e "/run/$unit" ]]
  mkdir -m 700 -- "$root"/{control,ipc,sealed}
  mkdir -m 700 "$root"/{vault,outbox,attestation}
  sudo -n mount -t tmpfs -o noswap,nodev,nosuid,noexec,size=1m,mode=0700,uid=61032,gid=61032 tmpfs "$root/vault"
  sudo -n mount -t tmpfs -o noswap,nodev,nosuid,noexec,size=513m,mode=2750,uid=61031,gid=61032 tmpfs "$root/outbox"
  sudo -n mount -t tmpfs -o noswap,nodev,nosuid,noexec,size=1m,mode=2750,uid=61032,gid=61031 tmpfs "$root/attestation"
  for phase in policy signer export sign upload; do
    mkfifo -m 600 -- "$root/control/$phase.credentials" "$root/control/$phase.ready"
  done
  sudo -n mount -t tmpfs -o "noswap,nodev,nosuid,size=1536m,mode=0700,uid=$(id -u),gid=$(id -g)" tmpfs "$root/sealed"
  populate "$root"
  sudo -n chown -hR root:root "$root/sealed"
  # Only reviewed public runtime files live on this filesystem.
  sudo -n chmod -R a+rX "$root/sealed"
  sudo -n mount -t tmpfs -o remount,ro,noswap,nodev,nosuid tmpfs "$root/sealed"
  sudo -n mkdir -m 700 -- "/run/$unit"
  sudo -n install -m 600 -o root -g root -- "$root/tools/docker.sha256" "/run/$unit/docker.sha256"
  sudo -n /usr/bin/python3 -IB -c 'import os,runpy,sys; from pathlib import Path; os.umask(0o077); Path(sys.argv[3]).write_text(runpy.run_path(sys.argv[1])["tree_digest"](Path(sys.argv[2])))' \
    "$scripts/production_seal.py" "$root/sealed" "/run/$unit/seal.sha256"
  sudo -n chown -hR 61031:61031 "$root/ram" "$root/ipc"
}

populate() {
  /usr/bin/python3 -IB "$scripts/production_seal.py" "$1"
}

if [[ "${BASH_SOURCE[0]}" == "$0" ]]; then case "$1" in
  prepare) prepare ;;
  cleanup) cleanup ;;
  *) exit 2 ;;
esac; fi
