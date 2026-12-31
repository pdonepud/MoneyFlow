"""Credential-free qualification for a disposable Linux VM. Emits fixed labels only."""
import ctypes
from dataclasses import dataclass
import json
import grp
import hashlib
import os
import pwd
import select
import shutil
from pathlib import Path
import re
import resource
import signal
import stat
import subprocess
import sys
import time


PATTERN = Path("/proc/sys/kernel/core_pattern")
CRASH_KERNEL = Path("/sys/kernel/kexec_crash_loaded")
TRACE = Path("/sys/kernel/tracing/instances")
ONLINE = Path("/sys/devices/system/cpu/online")
DOCKER_SOCKET = Path("/run/docker.sock")
PROBE_UID = 61039
PROBE_ENV = {"PATH": "/usr/bin:/bin", "HOME": "/nonexistent", "LANG": "C"}
RUNTIME_HELPER = re.compile(r"containerd-shim.*|runc|docker-proxy")
UNIT_SUFFIX = (".service", ".socket", ".timer", ".path")
OWNER_UNIT = {"/usr/share/apport/apport": "apport.service",
              "/usr/lib/systemd/systemd-coredump": "systemd-coredump.socket"}
OWNER_PACKAGES = {"/usr/share/apport/apport": {"apport", "apport-core-dump-handler"},
                  "/usr/lib/systemd/systemd-coredump": {"systemd-coredump"}}
interrupted = False

SERVICES = ("docker.service", "containerd.service")
COLLECTOR = re.compile(r"apport|coredump|whoopsie|kerneloops|kdump|crashreport|abrt", re.I)
CORE_SETTING = re.compile(r"^\s*-?kernel[./]core_pattern\s*=\s*(.*?)\s*$")
HANDLERS = {"/usr/share/apport/apport", "/usr/lib/systemd/systemd-coredump"}
CRASH_ID = "fc2e22bc6ee647b6b90729ab34a250b1"


class Rejected(Exception):
    """A predefined rejection code, never a host value."""


def require(ok, reason):
    if not ok:
        raise Rejected(reason)


def command(*args):
    return subprocess.run(args, check=True, timeout=5, stdin=subprocess.DEVNULL,
                          stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True).stdout


def core_class(value):
    if value == "core":
        return "ordinary"
    if value.startswith("|"):
        fields = value[1:].split()
        if (fields and fields[0] in HANDLERS and
                all(re.fullmatch(r"(?:--|%[a-zA-Z%])+|[0-9]+", arg) for arg in fields[1:])):
            return "known_pipe"
    return "unsupported"


def core_value():
    value = PATTERN.read_text()
    require(value.endswith("\n") and value.count("\n") == 1 and "\0" not in value, "malformed_policy")
    return value[:-1]


def policy_sources():
    files = [Path("/etc/sysctl.conf")]
    for dirname in ("/etc/sysctl.d", "/run/sysctl.d", "/usr/local/lib/sysctl.d", "/usr/lib/sysctl.d", "/lib/sysctl.d"):
        path = Path(dirname)
        if path.exists():
            files.extend(sorted(p for p in path.iterdir() if p.suffix == ".conf"))
    sources = set()
    for p in files:
        if p.is_symlink() and p.resolve(strict=True) == Path("/dev/null"):
            continue
        if not p.exists() and p == Path("/etc/sysctl.conf") and not p.is_symlink():
            continue
        st = p.stat()
        require(stat.S_ISREG(st.st_mode) and st.st_uid == 0 and not st.st_mode & 0o022 and st.st_size <= 1048576,
                "untrusted_sysctl_source")
        for line in p.read_text().splitlines():
            match = CORE_SETTING.match(line)
            if match:
                value = match[1]
                require(core_class(value) != "unsupported", "unknown_sysctl_writer")
                sources.add((p, value))
    # Inspect all candidate files conservatively, including shadowed definitions.
    return sources


def running():
    require(not interrupted, "interrupted")


def unit_properties(unit, *keys):
    output = command("systemctl", "show", *[f"--property={key}" for key in keys], unit)
    values = dict(line.split("=", 1) for line in output.splitlines())
    require(set(values) == set(keys), "systemd_unit_state_unverifiable")
    return values


def writer_state(owner=None):
    # Include inactive unit files and aliases, not only currently loaded units.
    names = {"apport.service", "apport-forward.socket", "apport-autoreport.path",
             "systemd-coredump.socket", "systemd-coredump-register.service",
             "systemd-coredumpd.service", "kdump-tools.service", "whoopsie.service"}
    for verb, options in (("list-units", ("--all", "--plain")), ("list-unit-files", ())):
        output = command("systemctl", verb, *options, "--no-legend", "--no-pager")
        for line in output.splitlines():
            fields = line.split()
            if fields and fields[0].endswith(UNIT_SUFFIX) and COLLECTOR.search(fields[0]):
                names.add(fields[0])
    sysctl = unit_properties("systemd-sysctl.service", "LoadState", "SubState", "TriggeredBy")
    require(sysctl["LoadState"] == "loaded" and sysctl["SubState"] in {"exited", "dead"} and
            not sysctl["TriggeredBy"], "sysctl_writer_not_idle")
    states = {}
    while pending := sorted(names - states.keys()):
        for unit in pending:
            require(re.fullmatch(r"[a-zA-Z0-9_.@:\\-]+", unit) and unit.endswith(UNIT_SUFFIX),
                    "unknown_writer_unit")
            state = unit_properties(unit, "LoadState", "ActiveState", "UnitFileState", "Triggers", "TriggeredBy")
            # A disabled or static unit can still be socket/path/timer activated.
            require(state["ActiveState"] == "inactive" and
                    (state["LoadState"] == "not-found" or
                     (state["LoadState"] == "masked" and state["UnitFileState"] in {"masked", "masked-runtime"})),
                    "policy_writer_may_activate")
            states[unit] = state
            names.update(state["TriggeredBy"].split())
            names.update(state["Triggers"].split())
    if owner:
        require(states[owner]["LoadState"] == "masked", "live_collector_owner_not_attested")
    require(not command("systemctl", "list-jobs", "--no-legend", "--no-pager").strip(), "systemd_jobs_present")
    return states, policy_sources()


def identify_owner(pattern):
    classification = core_class(pattern)
    require(classification != "unsupported", "unknown_live_policy")
    if classification == "ordinary":
        return None
    configured = pattern[1:].split()[0]
    handler = Path(configured).resolve(strict=True)
    st = handler.stat()
    require(stat.S_ISREG(st.st_mode) and st.st_uid == 0 and not st.st_mode & 0o022, "untrusted_collector")
    packages = command("dpkg-query", "-S", str(handler)).splitlines()
    require(len(packages) == 1 and ": " in packages[0], "collector_package_unresolved")
    package, path = packages[0].split(": ", 1)
    require(package in OWNER_PACKAGES[configured] and path == str(handler), "collector_package_unresolved")
    return OWNER_UNIT[configured]


def processes():
    rows = {}
    for entry in Path("/proc").iterdir():
        if not entry.name.isascii() or not entry.name.isdecimal():
            continue
        try:
            raw = (entry / "stat").read_text()
        except FileNotFoundError:
            continue  # An exited process cannot receive credentials.
        left, tail = raw.rstrip().rsplit(") ", 1)
        fields = tail.split()
        pid, name = int(entry.name), left.split("(", 1)[1]
        rows[pid] = (name, int(fields[1]), fields[19])
    return rows


def cgroup(pid):
    lines = (Path("/proc") / str(pid) / "cgroup").read_text().splitlines()
    require(len(lines) == 1 and lines[0].startswith("0::/"), "unified_cgroup_required")
    return lines[0][3:]


def raise_walk_error(error):
    raise error


def group_members(group):
    path = Path("/sys/fs/cgroup" + group)
    require(group.startswith("/") and ".." not in Path(group).parts and path.is_dir() and
            path.name.endswith((".service", ".scope")), "service_cgroup_unverifiable")
    members = set()
    for current, _, files in path.walk(on_error=raise_walk_error):
        require("cgroup.procs" in files, "service_cgroup_unverifiable")
        members.update(int(pid) for pid in (current / "cgroup.procs").read_text().splitlines())
    return members


def service_identity(unit, rows):
    info = unit_properties(unit, "MainPID", "ControlGroup", "ActiveState")
    pid = int(info["MainPID"])
    expected = "dockerd" if unit == "docker.service" else "containerd"
    require(info["ActiveState"] == "active" and pid > 1 and pid in rows and rows[pid][0] == expected and
            {p for p, row in rows.items() if row[0] == expected} == {pid} and
            cgroup(pid) == info["ControlGroup"], "daemon_identity_unknown")
    return pid, rows[pid][2], info["ControlGroup"]


def process_boundary():
    rows = processes()
    candidate = os.getpid()
    chain = {candidate}
    roots = set()
    while candidate > 1:
        name, parent, _ = rows[candidate]
        require(parent > 0 and parent not in chain, "invalid_ancestry")
        if name == "Runner.Worker":
            roots.add(candidate)
        chain.add(parent)
        candidate = parent
    require(len(roots) == 1 and {pid for pid, row in rows.items() if row[0] == "Runner.Worker"} == roots,
            "worker_identity_unknown")
    worker = next(iter(roots))
    worker_group = cgroup(worker)
    groups = {worker_group}
    for unit in SERVICES:
        pid, _, group = service_identity(unit, rows)
        roots.add(pid)
        groups.add(group)
    require(not any(COLLECTOR.search(name) for name, _, _ in rows.values()), "collector_process_present")
    affected = roots | {pid for pid, row in rows.items() if RUNTIME_HELPER.fullmatch(row[0])}
    members = {group: group_members(group) for group in groups}
    for pids in members.values():
        affected.update(pids)
    while children := {pid for pid, row in rows.items() if row[1] in affected} - affected:
        affected.update(children)
    require(affected <= rows.keys(), "process_inventory_changed")
    for pid in sorted(affected):
        proc = Path("/proc") / str(pid)
        limits = (proc / "limits").read_text()
        require(re.search(r"^Max core file size\s+0\s+0\s+bytes\s*$", limits, re.M), "effective_core_limit_nonzero")
    now = processes()
    require(all(now.get(pid) == rows[pid] for pid in affected) and cgroup(worker) == worker_group and
            all(group_members(group) == pids for group, pids in members.items()), "process_identity_changed")
    return {(pid, rows[pid][2]) for pid in roots}


def docker_endpoint():
    require(Path("/var/run/docker.sock").resolve(strict=True) == DOCKER_SOCKET, "docker_socket_unavailable")
    info = DOCKER_SOCKET.lstat()
    require(stat.S_ISSOCK(info.st_mode) and info.st_uid == 0, "docker_socket_unavailable")
    pid, born, group = service_identity("docker.service", processes())
    # With socket activation, the daemon holds the listening FD even if
    # SO_PEERCRED on this endpoint would identify the socket-creating PID 1.
    matches = []
    for line in Path("/proc/net/unix").read_text().splitlines()[1:]:
        fields = line.split()
        if (len(fields) == 8 and fields[7] in {"/run/docker.sock", "/var/run/docker.sock"} and
                fields[3:6] == ["00010000", "0001", "01"]):
            matches.append(fields[6])
    require(len(matches) == 1 and matches[0].isascii() and matches[0].isdecimal(), "docker_listener_unverifiable")
    owners = set()
    for fd in (Path("/proc") / str(pid) / "fd").iterdir():
        try:
            owners.add(os.readlink(fd))
        except FileNotFoundError:
            continue
    require(f"socket:[{matches[0]}]" in owners, "docker_listener_daemon_mismatch")
    return pid, born, group, info.st_dev, info.st_ino, info.st_ctime_ns, matches[0]


def inventory(endpoint):
    args = ("/usr/bin/docker", "--host", "unix:///run/docker.sock")
    values = []
    for argv in (("ps", "-q"), ("ps", "-aq", "--no-trunc"), ("volume", "ls", "-q"),
                 ("network", "ls", "-q", "--no-trunc")):
        require(docker_endpoint() == endpoint, "docker_endpoint_changed")
        values.append(tuple(sorted(command(*args, *argv).splitlines())))
        require(docker_endpoint() == endpoint, "docker_endpoint_changed")
    require(not values[0], "docker_workloads_present")
    return tuple(values[1:])


def crash_files():
    files = {}
    for root in (Path("/var/crash"), Path("/var/lib/systemd/coredump"), Path("/var/log/apport.log")):
        try:
            entries = [root, *root.iterdir()] if stat.S_ISDIR(root.lstat().st_mode) else [root]
        except FileNotFoundError:
            continue
        for entry in entries:
            info = entry.lstat()
            files[entry] = (info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)
    return files


def journal_cursor():
    rows = command("journalctl", "--system", "--quiet", "--no-pager", "-n", "1", "-o", "json",
                   "--output-fields=MESSAGE_ID").splitlines()
    require(len(rows) == 1, "journal_unavailable")
    cursor = json.loads(rows[0])["__CURSOR"]
    require(re.fullmatch(r"[a-zA-Z0-9=;_-]{1,512}", cursor), "journal_cursor_unverifiable")
    return cursor


def journal_idle(cursor):
    # Inspect presence only. Never forward the journal records or the cursor.
    matches = command("journalctl", "--system", "--quiet", "--no-pager", "--after-cursor", cursor,
                      "-o", "json", "--output-fields=MESSAGE_ID", f"MESSAGE_ID={CRASH_ID}",
                      "+", "_COMM=apport", "+", "_COMM=systemd-coredum", "+", "SYSLOG_IDENTIFIER=apport",
                      "+", "SYSLOG_IDENTIFIER=systemd-coredump")
    require(not matches.strip(), "crash_journal_activity")


def online_cpus():
    text = ONLINE.read_text().strip()
    require(re.fullmatch(r"\d+(?:-\d+)?(?:,\d+(?:-\d+)?)*", text), "online_cpus_unverifiable")
    cpus = set()
    for item in text.split(","):
        first, _, last = item.partition("-")
        lo, hi = int(first), int(last or first)
        require(0 <= lo <= hi < 8192, "online_cpus_unverifiable")
        cpus.update(range(lo, hi + 1))
    return cpus


def event_count(instance, cpus):
    stats = {p.parent.name: p for p in instance.glob("per_cpu/cpu*/stats")}
    require({f"cpu{cpu}" for cpu in cpus} <= stats.keys() and bool(cpus), "trace_cpu_coverage_unknown")
    count = 0
    for path in stats.values():
        fields = dict(re.findall(r"^(entries|overrun|commit overrun|dropped events):\s*(\d+)\s*$",
                                 path.read_text(), re.M))
        require(len(fields) == 4 and all(fields[k] == "0" for k in ("overrun", "commit overrun", "dropped events")),
                "trace_loss_or_unreadable")
        count += int(fields["entries"])
    return count


EVENT = "events/sched/sched_process_exec"


def trace_state(instance, cpus, active):
    mask = (instance / "tracing_cpumask").read_text().strip()
    require(re.fullmatch(r"[0-9a-fA-F]+(?:,[0-9a-fA-F]{8})*", mask), "trace_cpumask_unverifiable")
    bits = int(mask.replace(",", ""), 16)
    require(online_cpus() == cpus and all(bits & (1 << cpu) for cpu in cpus), "trace_cpu_coverage_unknown")
    require((instance / "tracing_on").read_text().strip() == ("1" if active else "0") and
            (instance / "current_tracer").read_text().strip() == "nop" and
            (instance / "set_event").read_text().split() == ["sched:sched_process_exec"] and
            (instance / EVENT / "enable").read_text().strip() == "1" and
            (instance / EVENT / "filter").read_text().strip() == "none" and
            all(line.lstrip().startswith("#") for line in (instance / EVENT / "trigger").read_text().splitlines()),
            "trace_configuration_changed")
    try:
        filters = [(instance / name).read_text().strip() for name in ("set_event_pid", "set_event_notrace_pid")]
    except (OSError, UnicodeError):
        raise Rejected("trace_pid_filters_unverifiable") from None
    require(not any(filters), "trace_pid_filters_restricted")
    return event_count(instance, cpus)


def live_policy():
    require(core_value() == "core" and CRASH_KERNEL.read_text() == "0\n", "policy_drift")


def probe_uid_idle():
    for p in Path("/proc").iterdir():
        if not p.name.isascii() or not p.name.isdecimal():
            continue
        try:
            status = (p / "status").read_text()
        except FileNotFoundError:
            continue
        match = re.search(r"^Uid:\s+(\d+)\s+(\d+)\s+(\d+)\s+(\d+)$", status, re.M)
        require(match is not None and PROBE_UID not in map(int, match.groups()), "probe_uid_in_use_or_unknown")


def helper(parent):
    # Invoked only after exec, with a fixed environment and three stdio FDs.
    require(os.getresuid() == os.getresgid() == (PROBE_UID,) * 3 and not os.getgroups() and
            os.getppid() == parent and os.access(".", os.W_OK), "probe_identity_invalid")
    libc = ctypes.CDLL(None)
    require(libc.prctl(1, signal.SIGKILL, 0, 0, 0) == 0 and os.getppid() == parent,
            "probe_parent_unverifiable")
    live_policy()
    require(libc.prctl(38, 1, 0, 0, 0) == 0 and libc.prctl(4, 1, 0, 0, 0) == 0
            and libc.prctl(3, 0, 0, 0, 0) == 1, "probe_dumpability_unknown")
    require(resource.getrlimit(resource.RLIMIT_CORE) == (0, 0), "probe_core_limits_nonzero")
    signal.signal(signal.SIGABRT, signal.SIG_DFL)
    os.write(1, b"R")
    require(os.read(0, 1) == b"A", "probe_not_armed")
    require(os.getppid() == parent, "probe_parent_unverifiable")
    live_policy()
    os.kill(os.getpid(), signal.SIGABRT)
    raise Rejected("crash_probe_inconclusive")


def await_ready(child):
    deadline = time.monotonic() + 3
    while time.monotonic() < deadline:
        running()
        readable, _, _ = select.select([child.stdout], [], [], 0.05)
        if readable:
            require(os.read(child.stdout.fileno(), 1) == b"R" and child.poll() is None, "probe_not_ready")
            return
    raise Rejected("probe_ready_timeout")


def reap(child):
    if child is None:
        return
    try:
        if child.poll() is None:
            child.kill()
        child.wait(timeout=2)
    except subprocess.TimeoutExpired:
        raise Rejected("probe_cleanup_unverified") from None
    finally:
        child.stdin.close()
        child.stdout.close()


def calibrate_trace(instance):
    tracing = instance / "tracing_on"
    tracing.write_text("0")
    (instance / EVENT / "enable").write_text("1")
    cpus = online_cpus()
    trace_state(instance, cpus, False)
    tracing.write_text("1")
    command("/usr/bin/true")
    require(trace_state(instance, cpus, True) > 0, "trace_calibration_failed")
    tracing.write_text("0")
    with (instance / "trace").open() as trace:
        sample = trace.read(131072)
    require(re.search(r"sched_process_exec: filename=/usr/bin/true\s", sample), "trace_calibration_failed")
    (instance / "trace").write_text("")
    require(trace_state(instance, cpus, False) == 0, "trace_reset_failed")
    return cpus


def trace_probe(instance, cpus, cwd, child):
    tracing = instance / "tracing_on"
    running()
    tracing.write_text("1")
    try:
        live_policy()
        require(trace_state(instance, cpus, True) == 0, "unexpected_exec_during_crash_window")
        require(child.poll() is None and os.write(child.stdin.fileno(), b"A") == 1, "probe_not_armed")
        for _ in range(40):
            running()
            live_policy()
            require(trace_state(instance, cpus, True) == 0, "unexpected_exec_during_crash_window")
            status = os.waitid(os.P_PID, child.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT)
            if status is not None:
                # Popen's return code alone discards the kernel's core flag.
                require(status.si_code == os.CLD_KILLED and status.si_status == signal.SIGABRT,
                        "crash_probe_inconclusive")
                child.wait(timeout=2)
                break
            time.sleep(0.05)
        else:
            raise Rejected("crash_probe_timeout")
        for _ in range(20):
            running()
            live_policy()
            require(trace_state(instance, cpus, True) == 0, "unexpected_exec_during_crash_window")
            time.sleep(0.05)
        require(trace_state(instance, cpus, True) == 0, "unexpected_exec_during_crash_window")
    finally:
        tracing.write_text("0")
    require(trace_state(instance, cpus, False) == 0, "unexpected_exec_during_crash_window")
    require(not any(cwd.iterdir()), "unexpected_probe_file")


def remove_trace(instance):
    failed = False
    for name, value in (("tracing_on", "0"), (EVENT + "/enable", "0"), ("trace", "")):
        try:
            (instance / name).write_text(value)
        except OSError:
            failed = True
    instance.rmdir()
    require(not failed, "trace_cleanup_unverified")


def configure_policy(old, owner, writers):
    running()
    require(writer_state(owner) == writers and core_value() == old and CRASH_KERNEL.read_text() == "0\n",
            "policy_changed_before_write")
    running()
    if old != "core":
        PATTERN.write_text("core\n")
    live_policy()


class MountStat(ctypes.Structure):
    # Linux statx UAPI. stx_mnt_id is at 0x90, and the buffer is 0x100 bytes.
    _fields_ = [("mask", ctypes.c_uint32), ("prefix", ctypes.c_byte * 140),
                ("mount_id", ctypes.c_uint64), ("tail", ctypes.c_byte * 104)]


def directory_identity(path, tracefs=False):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        info = os.fstat(fd)
        require(info.st_uid == 0 and not info.st_mode & 0o022, "resource_parent_unverifiable")
        if tracefs:
            fdinfo = Path(f"/proc/self/fdinfo/{fd}").read_text()
            match = re.search(r"^mnt_id:\s*([0-9]+)$", fdinfo, re.M)
            require(match is not None, "trace_mount_unverifiable")
            rows = Path("/proc/self/mountinfo").read_text().splitlines()
            entries = [line.split(" - ", 1) for line in rows if line.split()[0] == match[1]]
            require(len(entries) == 1 and entries[0][0].split()[4] == str(TRACE.parent) and
                    entries[0][1].split()[0] == "tracefs", "trace_mount_unverifiable")
        result = MountStat()
        # AT_EMPTY_PATH queries the already-open directory. Require the unique
        # ID so unmounting and reusing a legacy mount ID cannot satisfy readback.
        statx = ctypes.CDLL(None, use_errno=True).statx
        statx.argtypes = (ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_uint, ctypes.POINTER(MountStat))
        require(statx(fd, b"", 0x1000, 0x4000, ctypes.byref(result)) == 0 and
                result.mask & 0x4000 and result.mount_id > 0, "unique_mount_identity_unavailable")
        return result.mount_id, info.st_dev, info.st_ino
    finally:
        os.close(fd)


@dataclass(frozen=True)
class Resources:
    root: Path
    trace: Path

    @classmethod
    def for_run(cls, run, attempt):
        require(re.fullmatch(r"[1-9][0-9]{0,19}", run) and re.fullmatch(r"[1-9][0-9]{0,9}", attempt),
                "invalid_run_identity")
        name = f"mf-core-{run}-{attempt}"
        return cls(Path("/run") / name, TRACE / name)

    def mount_token(self):
        require(os.uname().machine == "x86_64", "unsupported_host")
        identity = (Path("/proc/sys/kernel/random/boot_id").read_text().strip(),
                    os.readlink("/proc/self/ns/mnt"), directory_identity(self.root.parent),
                    directory_identity(self.trace.parent, tracefs=True))
        return hashlib.sha256(json.dumps(identity).encode("ascii")).hexdigest()

    def verify_mounts(self, expected):
        try:
            actual = self.mount_token()
        except (OSError, ValueError, AttributeError, IndexError, Rejected):
            raise Rejected("resource_mounts_cleanup_unverified") from None
        require(actual == expected, "resource_mounts_cleanup_unverified")

    def verify_absence(self, expected):
        self.verify_mounts(expected)
        for path in (self.root, self.trace):
            try:
                path.lstat()
            except FileNotFoundError:
                continue
            except OSError:
                raise Rejected("owned_cleanup_unverified") from None
            raise Rejected("owned_cleanup_unverified")
        try:
            probe_uid_idle()
        except (OSError, UnicodeError, Rejected):
            raise Rejected("owned_cleanup_unverified") from None
        self.verify_mounts(expected)


def run_probe(paths, old, owner, writers, roots, expected_mounts):
    made_root = made_trace = False
    child = None
    try:
        # Signal handlers set a flag instead of raising between acquisition and
        # bookkeeping. Both cleanup scopes are active before the first mkdir.
        running()
        paths.verify_mounts(expected_mounts)
        paths.root.mkdir(mode=0o700)
        made_root = True
        cwd = paths.root / "probe"
        cwd.mkdir(mode=0o700)
        os.chown(cwd, PROBE_UID, PROBE_UID)
        code = paths.root / "helper.py"
        code.write_bytes(Path(__file__).read_bytes())
        code.chmod(0o444)
        paths.root.chmod(0o711)
        running()
        paths.trace.mkdir()
        made_trace = True
        cpus = calibrate_trace(paths.trace)
        files = crash_files()
        cursor = journal_cursor()
        require(process_boundary() == roots, "host_identity_changed_before_write")
        # Leave file mode in place until this single-job VM is discarded.
        paths.verify_mounts(expected_mounts)
        configure_policy(old, owner, writers)
        print("ordinary core policy verified", flush=True)
        running()
        child = subprocess.Popen(["/usr/bin/python3", "-IBS", str(code), "helper", str(os.getpid())],
                                 cwd=cwd, user=PROBE_UID, group=PROBE_UID, extra_groups=[],
                                 stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                 env=PROBE_ENV, close_fds=True)
        await_ready(child)
        trace_probe(paths.trace, cpus, cwd, child)
        journal_idle(cursor)
        require(crash_files() == files, "crash_file_inventory_changed")
        require(writer_state(owner) == writers and process_boundary() == roots,
                "host_identity_or_policy_writers_changed")
        live_policy()
    finally:
        try:
            reap(child)
        finally:
            try:
                if made_trace:
                    paths.verify_mounts(expected_mounts)
                    remove_trace(paths.trace)
            finally:
                if made_root:
                    paths.verify_mounts(expected_mounts)
                    require(shutil.rmtree.avoids_symlink_attacks, "scratch_cleanup_unverified")
                    shutil.rmtree(paths.root)


def qualify(paths, expected_mounts):
    require(os.geteuid() == 0 and os.uname().machine == "x86_64" and
            'VERSION_ID="24.04"' in Path("/etc/os-release").read_text().splitlines(), "unsupported_host")
    require(Path("/proc/1/comm").read_text().strip() == "systemd" and
            all(os.readlink(f"/proc/self/ns/{n}") == os.readlink(f"/proc/1/ns/{n}") for n in ("mnt", "pid", "user", "net", "cgroup")),
            "unexpected_host_namespace")
    require(resource.getrlimit(resource.RLIMIT_CORE) == (0, 0), "launcher_core_limit_nonzero")
    require(CRASH_KERNEL.read_text() == "0\n", "crash_kernel_loaded_or_unknown")
    for lookup in (pwd.getpwuid, grp.getgrgid):
        try:
            lookup(PROBE_UID)
        except KeyError:
            continue
        raise Rejected("probe_uid_or_gid_is_allocated")
    paths.verify_absence(expected_mounts)
    endpoint = docker_endpoint()
    before = inventory(endpoint)
    try:
        old = core_value()
        owner = identify_owner(old)
        writers = writer_state(owner)
        print("known policy writers inspected", flush=True)
        roots = process_boundary()
        print("live worker, daemon cgroups and runtime helpers have zero core limits", flush=True)
        run_probe(paths, old, owner, writers, roots, expected_mounts)
    finally:
        try:
            paths.verify_absence(expected_mounts)
            print("owned probe resources absent", flush=True)
        finally:
            require(inventory(endpoint) == before, "docker_endpoint_inventory_changed")
            print("Docker endpoint inventory parity verified", flush=True)
    running()
    live_policy()
    paths.verify_mounts(expected_mounts)
    print("core policy observed for this secretless probe only", flush=True)


def mark_interrupted(*_):
    global interrupted
    interrupted = True


def main(args):
    os.umask(0o077)
    if len(args) == 2 and args[0] == "helper":
        helper(int(args[1]))
    elif len(args) == 3 and args[0] == "mount-token":
        paths = Resources.for_run(*args[1:])
        require(os.geteuid() == 0, "mount_check_requires_root")
        print(paths.mount_token(), flush=True)
    elif len(args) == 4 and args[0] in {"qualify", "verify"}:
        paths = Resources.for_run(*args[1:3])
        expected_mounts = args[3]
        require(re.fullmatch(r"[a-f0-9]{64}", expected_mounts), "invalid_mount_evidence")
        for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
            signal.signal(sig, mark_interrupted)
        if args[0] == "qualify":
            qualify(paths, expected_mounts)
        else:
            require(os.geteuid() == 0, "cleanup_check_requires_root")
            paths.verify_absence(expected_mounts)
            running()
            print("independent owned-resource absence check passed", flush=True)
    else:
        raise Rejected("unsupported_invocation")


if __name__ == "__main__":
    try:
        main(sys.argv[1:])
    except Rejected as error:
        print(f"qualification blocked: {error}", flush=True)
        raise SystemExit(1) from None
    except Exception:
        print("qualification blocked: unavailable_or_unverifiable", flush=True)
        raise SystemExit(1) from None
