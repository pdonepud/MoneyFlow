#!/usr/bin/env bash
# Only run on a disposable GitHub-hosted Ubuntu 24.04 x64 VM.
set -euo pipefail
umask 077
ulimit -c 0
scripts=$(cd "$(dirname "$0")" && pwd -P)

cleanup() {
  [[ -n "${MF_ROOT:-}" ]] || return 0
  [[ "$(realpath -m -- "$MF_ROOT")" == "$MF_ROOT" &&
     "$(dirname "$MF_ROOT")" == "$RUNNER_TEMP" &&
     "$(basename "$MF_ROOT")" =~ ^moneyflow-prod\.[a-zA-Z0-9]{8}$ ]] || return 1
  [[ -d "$MF_ROOT" ]] || return 0
  local failed=0 ids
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
  if mountpoint -q "$MF_ROOT/ram"; then
    [[ "$(findmnt -n -o FSTYPE --mountpoint "$MF_ROOT/ram")" == tmpfs ]] || return 1
    sudo umount "$MF_ROOT/ram" || return 1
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
  rm -- reference package.deb
}

prepare() {
  [[ "$MF_RUNNER_CLASS" == github-hosted && "$RUNNER_OS/$RUNNER_ARCH" == Linux/X64 ]]
  [[ -z "${RUNNER_DEBUG:-}" && "$(uname -m)" == x86_64 ]]
  [[ "$(git rev-parse HEAD)" == "$GITHUB_SHA" && "$GITHUB_REF" == refs/heads/main &&
     "$GITHUB_EVENT_NAME" == workflow_dispatch && "$GITHUB_REPOSITORY" == pdonepud/MoneyFlow ]]
  [[ "$(realpath "$RUNNER_TEMP")" == "$RUNNER_TEMP" && -S /var/run/docker.sock ]]
  MF_ROOT=$(mktemp -d "$RUNNER_TEMP/moneyflow-prod.XXXXXXXX")
  trap 'cleanup' EXIT
  trap 'exit 1' INT TERM
  echo "MF_ROOT=$MF_ROOT" >> "$GITHUB_ENV"
  mkdir -m 700 "$MF_ROOT"/{ram,tools,bin}
  sudo swapoff -a
  [[ "$(wc -l < /proc/swaps)" -eq 1 ]]
  sudo mount -t tmpfs -o "noswap,nodev,nosuid,size=2048m,mode=0700,uid=$(id -u),gid=$(id -g)" tmpfs "$MF_ROOT/ram"
  [[ "$(findmnt -n -o FSTYPE --mountpoint "$MF_ROOT/ram")" == tmpfs ]]
  [[ "$(stat -c '%a:%u' "$MF_ROOT/ram")" == "700:$(id -u)" ]]
  mkdir -m 700 -p "$MF_ROOT"/ram/{home,upload-home,scratch,objects,work/supabase}
  cd "$MF_ROOT/tools"
  local ubuntu=https://security.ubuntu.com/ubuntu/pool/main
  local docker=https://download.docker.com/linux/ubuntu/dists/noble/pool/stable/amd64
  check_package "$ubuntu/o/openssh/openssh-client_9.6p1-3ubuntu13.20_amd64.deb" 5fb4429e9eff60a5b4ddb68ccf0c46ee67066b445794ede5fe181e64c4a8b795 ssh-keygen
  check_package "$ubuntu/p/python3.12/python3.12-minimal_3.12.3-1ubuntu0.19_amd64.deb" 88a2a37ce8d1d0bbf3a55728ece8c93b79542b9cbcac267a5431d766075498cd python3.12
  check_package "$docker/docker-ce-cli_28.0.4-1~ubuntu.24.04~noble_amd64.deb" b1069d84a0b4d9ecb196df7890e0aa872a738c227403507d0e9cb5aa7ce1568f docker
  check_package "$docker/docker-ce_28.0.4-1~ubuntu.24.04~noble_amd64.deb" fd13d5ecb1e6019ed7ecb6c10b9df67e21ccac7c99906fc95111e8c43e9f2113 dockerd
  [[ "$(readlink -f /usr/bin/python3)" == /usr/bin/python3.12 ]]
  [[ "$(/usr/bin/docker version --format '{{.Client.Version}}/{{.Server.Version}}/{{.Server.Os}}')" == 28.0.4/28.0.4/linux ]]
  HOME="$MF_ROOT/ram/home" bash "$scripts/ci_linux_tools.sh"
  /usr/bin/python3 -m venv --without-pip "$MF_ROOT/sdk"
  curl --proto '=https' --tlsv1.2 -fsSL --retry 3 https://files.pythonhosted.org/packages/44/3c/d717024885424591d5376220b5e836c2d5293ce2011523c9de23ff7bf068/pip-25.3-py3-none-any.whl -o pip.whl
  echo '9655943313a94722b7774661c21049070f6bbb0a1516bf02f7c8d5d9201514cd  pip.whl' | sha256sum --check --status
  /usr/bin/python3 -m zipfile -e pip.whl bootstrap
  PYTHONPATH="$PWD/bootstrap" "$MF_ROOT/sdk/bin/python" -sB -m pip --isolated --disable-pip-version-check install \
    --no-cache-dir --only-binary=:all: --require-hashes -r "$scripts/production-requirements.txt"
  rm -rf -- bootstrap pip.whl
  install -m 700 "$scripts/production_docker.py" "$MF_ROOT/bin/docker"
  local ref
  ref=$(/usr/bin/python3 -IB -c 'import runpy,sys; print(runpy.run_path(sys.argv[1])["DIGEST"])' "$scripts/production_docker.py")
  /usr/bin/docker pull --platform linux/amd64 "$ref"
  [[ "$(/usr/bin/docker image inspect --format '{{.Os}}/{{.Architecture}}' "$ref")" == linux/amd64 ]]
  cd "$GITHUB_WORKSPACE"
  trap - EXIT INT TERM
}

case "$1" in
  prepare) prepare ;;
  cleanup) cleanup ;;
  *) exit 2 ;;
esac
