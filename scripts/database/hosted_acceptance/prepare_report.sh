# Runs only during credential-free acceptance preparation. The child gets a
# fresh Bash with its original errexit, pipefail, and EXIT cleanup semantics.
report_preparation() {
  local -a ordered=(
    event.ref event.sha inventory.directory inventory.docker host.capacity
    host.identity host.ubuntu host.debug-architecture host.temp-path docker.socket
    host.phase-users core.read-pattern core.read-crash core.pattern core.shell-limits
    core.crash-kernel core.runner-worker core.dockerd core.containerd workspace.create
    swap.disable swap.inventory tmpfs.mount tmpfs.type tmpfs.owner-mode tmpfs.noswap
    workspace.layout tool.ssh-keygen tool.docker-cli tool.dockerd docker.daemon-pid
    docker.live-binary docker.listeners docker.version tool.supabase-age tool.python
    image.reference image.pull image.platform runtime.seal fixture.namespace
    fixture.mount fixture.noswap fixture.image-ref fixture.image-pull
  )
  local current=bootstrap next=0 line status invalid=0
  # Keep the reader in this shell so it retains the last observed checkpoint.
  shopt -s lastpipe
  if "$@" 2>/dev/null | while IFS= read -r line; do
    if ((next < ${#ordered[@]})) && [[ "$line" == "MF_PREP ${ordered[next]}" ]]; then
      current=${ordered[next]}
      next=$((next + 1))
      printf 'checkpoint %s\n' "$current"
    elif [[ "$line" == 'MF_PREP '* ]]; then
      invalid=1
    fi
  done; then
    if ((!invalid && next == ${#ordered[@]})); then
      printf 'preparation verified\n'
      return 0
    fi
    printf 'failed %s checkpoint_sequence_incomplete\n' "$current" >&2
    return 1
  else
    status=$?
    if ((invalid)); then
      printf 'failed diagnostic.sequence invalid_checkpoint_order\n' >&2
      return "$status"
    fi
    printf 'failed %s check_unsatisfied_or_unavailable\n' "$current" >&2
    return "$status"
  fi
}
