"""Linux-only, credential-free native PostgreSQL 17 compatibility smoke.

Uses two temporary, private Unix-socket clusters and the exact reviewed Bash
recipes. No Supabase, Docker, external storage, or production credentials.
This fixture targets upstream PGDG PostgreSQL 17.12.
"""
import ctypes
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import shutil
import signal
import socket
import stat
import struct
import subprocess
import sys
import tempfile
import time

import pgdg_prepare
import probe


PG_BIN = Path("/unconfigured-pgdg/bin")
PG_LIB = None
PG_SHARE = Path("/unconfigured-pgdg/share")
TOOLS = ("initdb", "postgres", "psql", "pg_dump", "pg_dumpall")
PORT = "55432"
START_TIMEOUT = 30
STOP_TIMEOUT = 30
PROC = Path("/proc")
SOCKET_NAME = f".s.PGSQL.{PORT}"
CLEANUP_UNVERIFIED = "Synthetic cleanup unverified; workspace retained"
REMOVAL_UNVERIFIED = "Synthetic workspace removal unverified"
LISTENER = b"""
SELECT jsonb_build_array(current_setting('data_directory'), current_setting('listen_addresses'),
 current_setting('unix_socket_directories'), current_setting('unix_socket_permissions'),
 current_setting('port'), pg_is_in_recovery(), current_setting('server_version_num'),
 current_setting('jit'));
"""
MAX_BYTES = 512 * 1024  # synthetic fixture only, not a production streaming limit

BOOTSTRAP = b"""
CREATE SCHEMA auth;
CREATE TABLE auth.probe_identity (id uuid PRIMARY KEY, label text NOT NULL);
CREATE TABLE auth.schema_migrations (id integer PRIMARY KEY);
CREATE SCHEMA storage;
CREATE TABLE storage.probe_object (id integer PRIMARY KEY, name text NOT NULL);
CREATE TABLE storage.buckets_vectors (id integer PRIMARY KEY);
CREATE TABLE storage.vector_indexes (id integer PRIMARY KEY);
"""
SEED = b"""
CREATE ROLE mf_probe_reader NOLOGIN;
CREATE TABLE public.mf_probe (id integer PRIMARY KEY, note text NOT NULL);
INSERT INTO public.mf_probe VALUES (1, E'first\\n-- second line'), (2, 'synthetic');
GRANT SELECT ON public.mf_probe TO mf_probe_reader;
INSERT INTO auth.probe_identity VALUES ('00000000-0000-4000-8000-000000000001', 'synthetic identity');
INSERT INTO auth.schema_migrations VALUES (1);
INSERT INTO storage.probe_object VALUES (1, 'synthetic object');
INSERT INTO storage.buckets_vectors VALUES (1);
INSERT INTO storage.vector_indexes VALUES (1);
"""
PARITY = b"""
SELECT jsonb_build_object(
 'finance', (SELECT jsonb_agg(to_jsonb(t) ORDER BY id) FROM public.mf_probe t),
 'identity', (SELECT jsonb_agg(to_jsonb(t) ORDER BY id) FROM auth.probe_identity t),
 'objects', (SELECT jsonb_agg(to_jsonb(t) ORDER BY id) FROM storage.probe_object t),
 'reader_select', has_table_privilege('mf_probe_reader', 'public.mf_probe', 'SELECT'),
 'reader_insert', has_table_privilege('mf_probe_reader', 'public.mf_probe', 'INSERT')
);
"""
EXCLUSIONS = b"""
SELECT jsonb_build_array((SELECT count(*) FROM auth.schema_migrations),
 (SELECT count(*) FROM storage.buckets_vectors), (SELECT count(*) FROM storage.vector_indexes));
"""


class SmokeError(Exception):
    pass


def environment(root, socket=None):
    # No inherited cloud credentials, PATH injection, PostgreSQL service files,
    # proxy settings, or shell initialization. PGPASSWORD is a dummy value
    # required by the unchanged script and not used by the socket-only server.
    env = {"PATH": f"{PG_BIN}:/usr/bin:/bin", "HOME": str(root), "LC_ALL": "C",
           "PGUSER": "postgres", "PGDATABASE": "postgres", "PGPORT": PORT,
           "PGSSLMODE": "disable", "PGPASSWORD": "synthetic-unused"}
    if PG_LIB is not None:
        env["LD_LIBRARY_PATH"] = str(PG_LIB)
    if socket is not None:
        if socket.parent != root or socket.name != "socket":
            raise SmokeError("Unexpected socket path")
        env["PGHOST"] = str(socket)
    return env


def command(argv, env, *, data=None, timeout=45, accepted=(0,)):
    """Only trusted, bounded synthetic commands; no SQL or stderr in CI logs."""
    input_args = {"stdin": subprocess.DEVNULL} if data is None else {"input": data}
    result = subprocess.run([str(a) for a in argv], env=env, **input_args,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout)
    if result.returncode not in accepted or len(result.stdout) > MAX_BYTES:
        raise SmokeError(f"Synthetic {Path(argv[0]).name} failed (exit {result.returncode})")
    return result


def inventory(root):
    if sys.platform != "linux" or os.getuid() == 0:
        raise SmokeError("Require a non-root Linux runner")
    values = {}
    for name in TOOLS:
        path = PG_BIN / name
        if not path.is_file() or not os.access(path, os.X_OK):
            raise SmokeError(f"Missing verified PostgreSQL 17 {name}")
        version = command([path, "--version"], environment(root)).stdout.decode().strip()
        if version != f"{name} (PostgreSQL) 17.12 (Ubuntu 17.12-1.pgdg24.04+1)":
            raise SmokeError(f"Unexpected pinned PostgreSQL version for {name}")
        with path.open("rb") as executable:
            values[name] = {"version": version, "sha256": hashlib.file_digest(executable, "sha256").hexdigest()}
    for name in ("bash", "sed", "awk", "uniq"):
        path = Path("/usr/bin") / name
        if not path.is_file() or not os.access(path, os.X_OK):
            raise SmokeError(f"Missing native recipe utility {name}")
    return values


def enable_subreaper():
    """Adopt orphaned descendants even when PostgreSQL children call setsid()."""
    libc = ctypes.CDLL(None, use_errno=True)
    libc.prctl.argtypes = (ctypes.c_int, ctypes.c_ulong, ctypes.c_ulong,
                          ctypes.c_ulong, ctypes.c_ulong)
    libc.prctl.restype = ctypes.c_int
    PR_SET_CHILD_SUBREAPER = 36
    PR_GET_CHILD_SUBREAPER = 37
    observed = ctypes.c_int()
    if (libc.prctl(PR_SET_CHILD_SUBREAPER, 1, 0, 0, 0) != 0
            or libc.prctl(PR_GET_CHILD_SUBREAPER, ctypes.addressof(observed), 0, 0, 0) != 0
            or observed.value != 1):
        raise SmokeError("Cannot verify Linux child subreaper")
    if (not hasattr(os, "pidfd_open") or not hasattr(signal, "pidfd_send_signal")
            or signal.getsignal(signal.SIGCHLD) != signal.SIG_DFL):
        raise SmokeError("Cannot safely track Linux child processes")
    if ((PROC / "self").resolve(strict=True).name != str(os.getpid())
            or not hasattr(socket, "SO_PEERCRED")):
        raise SmokeError("Cannot verify Linux process or socket visibility")
    # Establish kernel support before launching any cluster.
    with_pidfd = os.pidfd_open(os.getpid())
    try:
        signal.pidfd_send_signal(with_pidfd, 0)
    finally:
        os.close(with_pidfd)


def proc_fields(path):
    # The comm field can contain spaces or parentheses. PPID, session and start
    # time follow its final closing parenthesis in Linux /proc/<pid>/stat.
    _, separator, remainder = path.read_bytes().rpartition(b") ")
    fields = remainder.split()
    if not separator or len(fields) < 20:
        raise SmokeError("Invalid Linux process metadata")
    return fields


@dataclass(frozen=True)
class PostmasterIdentity:
    start_ticks: int
    executable: tuple[int, int]


def postmaster_identity(pid, expected_executable):
    proc = PROC / str(pid)
    fields = proc_fields(proc / "stat")
    executable = (proc / "exe").stat()
    if (int(fields[1]) != os.getpid() or int(fields[3]) != pid
            or proc.stat().st_uid != os.geteuid()
            or (executable.st_dev, executable.st_ino) != expected_executable):
        raise SmokeError("Synthetic supervisor identity mismatch")
    return PostmasterIdentity(int(fields[19]), expected_executable)


def require_no_children():
    # After the exact supervisor has been reaped, its living descendants have
    # either exited or been reparented to this subreaper. All other subprocesses
    # of this single-threaded smoke script are synchronous and already reaped.
    # Scan PPIDs rather than process names or the original process group.
    own_pid = os.getpid()
    for proc in PROC.iterdir():
        if not proc.name.isdecimal():
            continue
        try:
            fields = proc_fields(proc / "stat")
        except (FileNotFoundError, ProcessLookupError):
            continue  # A process that disappeared from procfs cannot be live here.
        if int(fields[1]) == own_pid:
            raise SmokeError("Unexpected remaining synthetic descendant")


def require_absent(path):
    try:
        path.lstat()
    except FileNotFoundError:
        return
    raise SmokeError("Unexpected remaining synthetic path")


def tcp_listener_inodes(socket_table):
    header = socket_table.readline().split()
    if (header[:2] != ["sl", "local_address"] or len(header) < 12
            or header[2] not in {"rem_address", "remote_address"} or header[3] != "st"
            or header[-1] != "inode"):
        raise SmokeError("Invalid kernel TCP table header")
    listeners = set()
    for row in socket_table:
        fields = row.split()
        if len(fields) < 10 or len(fields[3]) != 2:
            raise SmokeError("Invalid kernel TCP table entry")
        state = int(fields[3], 16)
        inode = int(fields[9])
        if state == 0x0A:
            listeners.add(inode)
    return listeners


def phase(name):
    print(json.dumps({"phase": name, "status": "passed"}), flush=True)


class Cluster:
    def __init__(self, root):
        self.root = root
        self.socket = root / "socket"
        self.socket_path = self.socket / SOCKET_NAME
        self.socket_lock = self.socket / f"{SOCKET_NAME}.lock"
        self.data = root / "data"
        self.pid_file = self.data / "postmaster.pid"
        self.env = environment(root, self.socket)
        self.process = None
        self.pidfd = None
        self.identity = None
        self.stopped = False
        self.cleanup_failed = False
        self.startup_timed_out = False

    def start(self):
        self.root.mkdir(mode=0o700)
        self.socket.mkdir(mode=0o700)
        command([PG_BIN / "initdb", "-D", self.data, "-L", PG_SHARE, "--username=postgres", "--encoding=UTF8",
                 "--no-locale", "--auth-local=trust", "--auth-host=reject"], self.env)
        require_absent(self.pid_file)
        require_absent(self.socket_path)
        require_absent(self.socket_lock)
        postgres = PG_BIN / "postgres"
        executable = postgres.stat()
        with (self.root / "postgres.log").open("xb") as log:
            self.process = subprocess.Popen(
                [str(postgres), "-D", str(self.data), "-h", "", "-k", str(self.socket),
                 "-p", PORT, "-c", "unix_socket_permissions=0700", "-c", "max_connections=10",
                 "-c", "shared_buffers=32MB", "-c", "restart_after_crash=off", "-c", "jit=off"],
                env=self.env, stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                start_new_session=True, close_fds=True,
            )
        # The child has not been waited on, so even an exited child still owns
        # its PID. All subsequent signals use this kernel handle, never a PID.
        self.pidfd = os.pidfd_open(self.process.pid)
        self.identity = postmaster_identity(self.process.pid, (executable.st_dev, executable.st_ino))
        try:
            self.wait_until_ready()
        except TimeoutError:
            self.startup_timed_out = True
            raise SmokeError("Synthetic PostgreSQL startup timed out") from None
        except subprocess.TimeoutExpired:
            self.startup_timed_out = True
            raise SmokeError("Synthetic PostgreSQL readiness query timed out") from None

    def verify_supervisor(self):
        if self.identity is None or self.pidfd is None:
            raise SmokeError("Synthetic supervisor identity unavailable")
        if postmaster_identity(self.process.pid, self.identity.executable) != self.identity:
            raise SmokeError("Synthetic supervisor identity changed")

    def ready_on_private_socket(self):
        try:
            lines = self.pid_file.read_text(encoding="ascii").splitlines()
        except FileNotFoundError:
            return False
        if not lines or not lines[0].strip():
            return False  # PostgreSQL may still be creating the file.
        if lines[0] != str(self.process.pid):
            raise SmokeError("Synthetic PID file does not identify the tracked supervisor")
        if len(lines) < 8 or lines[7].strip() != "ready":
            return False
        if lines[1] != str(self.data) or lines[3:6] != [PORT, str(self.socket), ""]:
            raise SmokeError("Synthetic PID file does not identify the private listener")
        try:
            socket = self.socket_path.lstat()
        except FileNotFoundError:
            return False
        if (not stat.S_ISSOCK(socket.st_mode) or stat.S_IMODE(socket.st_mode) != 0o700
                or socket.st_uid != os.geteuid()):
            raise SmokeError("Unexpected synthetic PostgreSQL socket")
        return True

    def verify_socket_peer(self, timeout):
        credential = struct.Struct("@iII")
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
            client.settimeout(timeout)
            client.connect(str(self.socket_path))
            pid, uid, _ = credential.unpack(
                client.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, credential.size)
            )
        if pid != self.process.pid or uid != os.geteuid():
            raise SmokeError("Synthetic Unix socket peer identity mismatch")

    def wait_until_ready(self):
        deadline = time.monotonic() + START_TIMEOUT
        while (remaining := deadline - time.monotonic()) > 0:
            if self.process.poll() is not None:
                raise SmokeError("Synthetic PostgreSQL exited during startup")
            if self.ready_on_private_socket():
                self.verify_supervisor()
                directory = self.socket.lstat()
                self.verify_socket_peer(min(remaining, 5))
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                state = self.query(LISTENER, timeout=min(remaining, 5))
                if (state != [str(self.data), "", str(self.socket), "0700", PORT, False, "170012", "off"]
                        or not stat.S_ISDIR(directory.st_mode)
                        or stat.S_IMODE(directory.st_mode) != 0o700
                        or directory.st_uid != os.geteuid()):
                    raise SmokeError("Unexpected synthetic PostgreSQL listener")
                if not self.ready_on_private_socket():
                    raise SmokeError("Synthetic listener disappeared during startup")
                self.verify_supervisor()
                if time.monotonic() < deadline:
                    return
                break
            time.sleep(min(remaining, 0.05))
        raise TimeoutError

    def verify_no_tcp_listener(self):
        self.verify_supervisor()
        proc = PROC / str(self.process.pid)
        socket_ids = set()
        for descriptor in (proc / "fd").iterdir():
            target = os.readlink(descriptor)
            if target.startswith("socket:[") and target.endswith("]"):
                socket_ids.add(int(target[8:-1]))
        if not socket_ids:
            raise SmokeError("Synthetic supervisor socket inventory unavailable")
        for table in ("tcp", "tcp6"):
            with (proc / "net" / table).open("r", encoding="ascii") as rows:
                if socket_ids & tcp_listener_inodes(rows):
                    raise SmokeError("Synthetic supervisor owns a TCP listener")
        self.verify_supervisor()

    def verify_cleanup(self):
        require_no_children()
        for path in (self.pid_file, self.socket_path, self.socket_lock):
            require_absent(path)
        # A socket pathname can be unlinked while the endpoint is still bound.
        # Linux procfs adds a fixed header and the optional path as field eight.
        with (PROC / "net" / "unix").open("rb") as sockets:
            if sockets.readline().split() != [
                b"Num", b"RefCount", b"Protocol", b"Flags", b"Type", b"St", b"Inode", b"Path"
            ]:
                raise SmokeError("Cannot verify Linux Unix socket inventory")
            socket_path = os.fsencode(self.socket_path)
            for line in sockets:
                fields = line.rstrip(b"\n").split(maxsplit=7)
                if len(fields) < 7:
                    raise SmokeError("Cannot verify Linux Unix socket inventory")
                if len(fields) == 8 and fields[7] == socket_path:
                    raise SmokeError("Synthetic Unix socket remains bound")

    def stop(self):
        if self.cleanup_failed:
            raise SmokeError(CLEANUP_UNVERIFIED)
        try:
            if self.process is not None and not self.stopped:
                status = self.process.poll()
                if status is not None:
                    raise SmokeError("Synthetic supervisor exited before fast shutdown")
                try:
                    self.verify_supervisor()
                    signal.pidfd_send_signal(self.pidfd, signal.SIGINT)
                except (SmokeError, OSError, ValueError):
                    # Reap if it exits. With ambiguous identity or delivery
                    # there is no safe fallback signal and no cleanup receipt.
                    self.process.wait(timeout=STOP_TIMEOUT)
                    raise
                status = self.process.wait(timeout=STOP_TIMEOUT)
                if status != 0 or self.startup_timed_out:
                    raise SmokeError("Synthetic supervisor exit unverified")
                self.stopped = True
            self.verify_cleanup()
        except (SmokeError, OSError, ValueError, subprocess.SubprocessError):
            self.cleanup_failed = True
            raise SmokeError(CLEANUP_UNVERIFIED) from None
        finally:
            if self.pidfd is not None:
                fd, self.pidfd = self.pidfd, None
                try:
                    os.close(fd)
                except OSError:
                    self.cleanup_failed = True
                    raise SmokeError(CLEANUP_UNVERIFIED) from None

    def sql(self, data, *, timeout=45):
        return command([PG_BIN / "psql", "-X", "-qAt", "--no-password", "-v", "ON_ERROR_STOP=1"],
                       self.env, data=data, timeout=timeout).stdout

    def query(self, data, *, timeout=45):
        return json.loads(self.sql(data, timeout=timeout))

    def export(self):
        dumps = []
        for plan in probe.build_plans():
            opts = dict(plan.env)
            for key in probe.ENDPOINT:
                opts.pop(key)
            if set(opts) & set(self.env):
                raise SmokeError("Recipe options changed connection settings")
            data = command(["/usr/bin/bash", "--noprofile", "--norc", "-s"],
                           {**self.env, **opts}, data=plan.script.encode()).stdout
            verify_dump(plan.kind, data)
            dumps.append(data)
            phase(f"export.{plan.kind}")
        return dumps


def verify_dump(kind, data):
    if not data:
        raise SmokeError("Empty native dump")
    emitted_timeout = b"SET transaction_timeout = 0;" in data.splitlines()
    # The schema sed pipeline marks this PG17 statement as a comment, then its
    # final EXTRA_SED removes the comment. The data recipe keeps the statement.
    if (kind == "schema" and emitted_timeout) or (kind == "data" and not emitted_timeout):
        raise SmokeError("PostgreSQL 17 transaction_timeout recipe parity failed")


def verify_parity(source, target, source_exclusions, target_exclusions):
    if source != target or source.get("reader_select") is not True or source.get("reader_insert") is not False:
        raise SmokeError("Synthetic row or grant parity mismatch")
    if source_exclusions != [1, 1, 1] or target_exclusions != [0, 0, 0]:
        raise SmokeError("Excluded-table contents unexpectedly restored")
    if len(source.get("finance") or []) != 2 or len(source.get("identity") or []) != 1 or len(source.get("objects") or []) != 1:
        raise SmokeError("Incomplete synthetic source")


def cleanup(root, *clusters):
    failures = False
    for cluster in clusters:
        try:
            cluster.stop()
        except (SmokeError, OSError):
            failures = True
    if failures:
        raise SmokeError(CLEANUP_UNVERIFIED)
    try:
        require_no_children()
        shutil.rmtree(root)
        require_absent(root)
    except (SmokeError, OSError, ValueError):
        raise SmokeError(REMOVAL_UNVERIFIED) from None


def run():
    if sys.platform != "linux" or os.getuid() == 0:
        raise SmokeError("This test is Linux non-root only")
    os.umask(0o077)
    enable_subreaper()
    root = Path(tempfile.mkdtemp(prefix="mf-native-smoke-", dir="/tmp"))
    source, target = Cluster(root / "source"), Cluster(root / "target")
    original_error = None
    try:
        tools = inventory(root)
        phase("runtime_version_and_hashes")
        # Run sequentially. The source is stopped before initialising the target.
        source.start()
        phase("source.private_socket_and_identity")
        source.verify_no_tcp_listener()
        phase("source.kernel_tcp")
        source.sql(BOOTSTRAP + SEED)
        before = source.query(PARITY)
        excluded_before = source.query(EXCLUSIONS)
        dumps = source.export()
        if source.query(PARITY) != before:
            raise SmokeError("Source changed during export")
        source.stop()
        phase("source.verified_shutdown")
        target.start()
        phase("target.private_socket_and_identity")
        target.verify_no_tcp_listener()
        phase("target.kernel_tcp")
        target.sql(BOOTSTRAP)
        for data in dumps:
            target.sql(data)
        phase("target.restore")
        verify_parity(before, target.query(PARITY), excluded_before, target.query(EXCLUSIONS))
        phase("target.rows_grants_and_exclusions")
        target.stop()
        phase("target.verified_shutdown")
    except BaseException as error:
        original_error = error
        raise
    finally:
        try:
            cleanup(root, target, source)
        except SmokeError as cleanup_error:
            if original_error is None:
                raise
            original_error.add_note(str(cleanup_error))
    phase("workspace.removed")
    return {"scope": "native-pg17.12-synthetic-only", "tools": tools, "recipe_modes": list(probe.ORDER),
            "synthetic_rows_grants_exclusions": "passed", "cleanup": "verified",
            "supabase_image_equivalence": "not-tested", "production_qualified": False}


if __name__ == "__main__":
    try:
        if len(sys.argv) != 2 or sys.platform != "linux" or os.geteuid() == 0:
            raise SmokeError("Require a verified payload on a non-root Linux runner")
        PG_BIN, PG_LIB, PG_SHARE = pgdg_prepare.verify_runtime(Path(sys.argv[1]))
        phase("runtime.native_dependencies")
        print(json.dumps(run(), indent=2))
    except (SmokeError, pgdg_prepare.PreparationError, probe.ProbeError, OSError, ValueError,
            subprocess.SubprocessError, KeyboardInterrupt) as error:
        # Do not expose SQL, connection parameters, or child diagnostic output.
        print(f"Native smoke failed: {error if isinstance(error, SmokeError) else type(error).__name__}", file=sys.stderr)
        for note in getattr(error, "__notes__", ()):
            if note in (CLEANUP_UNVERIFIED, REMOVAL_UNVERIFIED):
                print(note, file=sys.stderr)
        sys.exit(1)
