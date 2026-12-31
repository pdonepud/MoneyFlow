# Sourced by trusted launcher and cleanup shell on the dedicated runner.
# The secretless preparation harness overrides this builtin-only hook.
prep_checkpoint() { :; }

safe_core_policy() {
  prep_checkpoint core.pattern
  [[ "$1" == core ]] || return 1
  prep_checkpoint core.shell-limits
  [[ "$2" == 0 && "$3" == 0 ]] || return 1
  prep_checkpoint core.crash-kernel
  [[ "$4" == 0 ]]
}

suppressed_cores() {
  local pattern crash name ids pid limits
  prep_checkpoint core.read-pattern
  IFS= read -r pattern < /proc/sys/kernel/core_pattern || return 1
  prep_checkpoint core.read-crash
  IFS= read -r crash < /sys/kernel/kexec_crash_loaded || return 1
  safe_core_policy "$pattern" "$(ulimit -Sc)" "$(ulimit -Hc)" "$crash" || return 1
  # These already-running host processes participate in the initial GitHub or
  # Docker handoff. Child service limits do not constrain their own dumps.
  for name in 'Runner[.]Worker' dockerd containerd; do
    case "$name" in
      'Runner[.]Worker') prep_checkpoint core.runner-worker ;;
      dockerd) prep_checkpoint core.dockerd ;;
      containerd) prep_checkpoint core.containerd ;;
    esac
    ids=$(pgrep -x "$name") || return 1
    while IFS= read -r pid; do
      [[ "$pid" =~ ^[1-9][0-9]*$ ]] || return 1
      limits=$(sudo -n /usr/bin/cat "/proc/$pid/limits") || return 1
      grep -Eq '^Max core file size[[:space:]]+0[[:space:]]+0[[:space:]]+bytes[[:space:]]*$' <<< "$limits" || return 1
    done <<< "$ids"
  done
}

discard_vault() {
  local path=$1/vault status
  if mountpoint -q "$path"; then
    [[ "$(findmnt -no FSTYPE --mountpoint "$path")" == tmpfs ]] || return 1
    sudo -n umount "$path" || return 1
    if mountpoint -q "$path"; then return 1; else status=$?; fi
    [[ $status == 32 ]]
  else
    status=$?
    [[ $status == 32 && ${2:-optional} != required ]]
  fi
}

phase_users_idle() {
  local owners pattern='(^|[[:space:]])6103[12]([[:space:]]|$)'
  if [[ "${1:-}" == signer ]]; then pattern='(^|[[:space:]])61032([[:space:]]|$)'; fi
  owners=$(ps -e -o ruid=,euid=,suid=) || return 1
  [[ -n "$owners" && ! "$owners" =~ $pattern ]]
}

stop_verified_unit() {
  local unit=$1 loaded state group field jobs
  loaded=$(systemctl list-units --all --plain --no-legend "$unit") || return 1
  if [[ -n "$loaded" ]]; then
    sudo -n systemctl stop "$unit" || return 1
    loaded=$(systemctl list-units --all --plain --no-legend "$unit") || return 1
    if [[ -n "$loaded" ]]; then
      state=$(systemctl show -p ActiveState --value "$unit") || return 1
      [[ "$state" == inactive || "$state" == failed ]] || return 1
      for field in MainPID ControlPID; do
        state=$(systemctl show -p "$field" --value "$unit") || return 1
        [[ "$state" == 0 ]] || return 1
      done
    fi
  fi
  jobs=$(systemctl list-jobs --no-legend --no-pager) || return 1
  [[ " $jobs " != *" $unit "* ]] || return 1
  group="/sys/fs/cgroup/system.slice/$unit"
  [[ -r /sys/fs/cgroup/cgroup.controllers ]] || return 1
  if [[ -e "$group" ]]; then grep -qx 'populated 0' "$group/cgroup.events" || return 1; fi
}

no_dump_containers() {
  local ids
  ids=$(/usr/bin/docker --host unix:///var/run/docker.sock ps -aq --no-trunc --filter "label=moneyflow.backup=$1") || return 1
  [[ -z "$ids" ]]
}

freeze_volume() {
  local path=$1 options
  [[ "$(findmnt -no FSTYPE --mountpoint "$path")" == tmpfs ]] || return 1
  sudo -n mount -t tmpfs -o remount,ro,noswap,nodev,nosuid,noexec tmpfs "$path" || return 1
  options=$(findmnt -no FS-OPTIONS --mountpoint "$path") || return 1
  [[ ",$options," == *,ro,* && ",$options," == *,noswap,* ]]
}
