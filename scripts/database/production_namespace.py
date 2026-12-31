"""Trusted, credential-free Linux namespace setup. Invoked in a fresh mount/PID namespace."""
import ctypes
import errno
import hashlib
import json
import os
from pathlib import Path
import stat
import subprocess
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))
from production_seal import PHASE_UID, SIGNER_UID, tree_digest


def require(ok):
    if not ok:
        raise RuntimeError("Namespace setup rejected")


def mount(*args):
    subprocess.run(["/usr/bin/mount", *args], check=True, stdin=subprocess.DEVNULL,
                   stdout=subprocess.DEVNULL, close_fds=True)


def mount_flags(path):
    for line in Path("/proc/self/mountinfo").read_text().splitlines():
        fields, fs = line.split(" - ")
        parts = fields.split()
        if parts[4] == str(path):
            kind, _, superopts = fs.split()[:3]
            return kind, set(parts[5].split(",")), set(superopts.split(","))
    raise RuntimeError("Missing mount")


def lock_syscalls(sec):
    """Retain ordinary fork/thread creation, refuse new namespaces and executable memfds."""
    class Compare(ctypes.Structure):
        _fields_ = [("arg", ctypes.c_uint), ("op", ctypes.c_int),
                    ("mask", ctypes.c_uint64), ("value", ctypes.c_uint64)]
    sec.seccomp_init.argtypes = [ctypes.c_uint32]
    sec.seccomp_init.restype = ctypes.c_void_p
    sec.seccomp_rule_add_array.argtypes = [ctypes.c_void_p, ctypes.c_uint32, ctypes.c_int,
                                          ctypes.c_uint, ctypes.POINTER(Compare)]
    sec.seccomp_load.argtypes = sec.seccomp_release.argtypes = [ctypes.c_void_p]
    ctx = sec.seccomp_init(0x7fff0000)  # SCMP_ACT_ALLOW
    require(ctx)
    def deny(name, error=errno.EPERM, comparison=None):
        nr = sec.seccomp_syscall_resolve_name(name.encode())
        require(nr >= 0)
        require(sec.seccomp_rule_add_array(ctx, 0x50000 | error, nr, int(comparison is not None),
                                          ctypes.byref(comparison) if comparison else None) == 0)
    try:
        for name in ("mount", "umount2", "unshare", "setns", "open_tree", "move_mount",
                     "mount_setattr", "fsopen", "fspick", "fsmount", "pivot_root", "chroot",
                     "open_by_handle_at", "ptrace", "process_vm_writev", "pidfd_getfd",
                     "bpf", "memfd_create", "userfaultfd", "io_uring_setup", "shmat",
                     "init_module", "finit_module", "kexec_load", "personality"):
            deny(name)
        deny("clone3", errno.ENOSYS)
        for flag in (0x80, 0x20000, 0x2000000, 0x4000000, 0x8000000, 0x10000000,
                     0x20000000, 0x40000000):
            deny("clone", comparison=Compare(0, 7, flag, flag))  # SCMP_CMP_MASKED_EQ
        require(sec.seccomp_load(ctx) == 0)
    finally:
        sec.seccomp_release(ctx)


def mount_phase_storage(root, tree, phase, uid):
    signer_phase = phase in ("signer", "sign")
    job = tree / root.relative_to("/")
    def attach(name, dest, owner, group, mode, readonly=False):
        path = root / name
        kind, options, superopts = mount_flags(path)
        require(kind == "tmpfs" and {"nosuid", "nodev", "noexec"} <= options
                and "noswap" in options | superopts and ("ro" in superopts) == readonly)
        info = path.lstat()
        require(stat.S_ISDIR(info.st_mode) and stat.S_IMODE(info.st_mode) == mode
                and (info.st_uid, info.st_gid) == (owner, group))
        mount("--bind", path, job / dest)
        require((job / dest).stat().st_dev == info.st_dev)
    if phase != "broker":
        attach("vault" if signer_phase else "ram", "ram", uid, uid, 0o700)
    if phase in ("export", "sign", "upload"):
        attach("outbox", "outbox", PHASE_UID, SIGNER_UID, 0o2750, phase != "export")
    if phase in ("sign", "upload"):
        attach("attestation", "attestation", SIGNER_UID, PHASE_UID, 0o2750, phase == "upload")


def verify_network(phase, parent, synthetic):
    actual = os.readlink("/proc/self/ns/net")
    private = synthetic or phase not in ("export", "upload")
    require((actual != parent) == private)
    if private:
        interfaces = [line.split(":", 1)[0].strip() for line in
                      Path("/proc/net/dev").read_text().splitlines()[2:]]
        require(interfaces == ["lo"])
    return actual


def isolated(root, phase, *, worker="/opt/moneyflow/scripts/database/production_worker.py",
             policy_sha=None, public_fixture=None, store_socket=None):
    require(os.getuid() == 0 and os.getpid() == 1 and phase in
            {"policy", "signer", "export", "sign", "upload", "broker"})
    tree = root / "sealed"
    kind, opts, superopts = mount_flags(tree)
    require(kind == "tmpfs" and {"ro", "nosuid", "nodev"} <= opts and "ro" in superopts
            and "noswap" in opts | superopts)
    kind, opts, superopts = mount_flags(root / "ram")
    require(kind == "tmpfs" and {"nosuid", "nodev", "noexec"} <= opts
            and "noswap" in opts | superopts and len(Path("/proc/swaps").read_text().splitlines()) == 1)
    expected = Path("/run") / root.name / "seal.sha256"
    require(expected.stat().st_uid == 0 and expected.stat().st_mode & 0o077 == 0)
    if tree_digest(tree) != expected.read_text().strip():
        raise RuntimeError("Sealed inventory mismatch")
    if (os.readlink("/proc/self/ns/mnt") == os.environ["MF_PARENT_MOUNT_NS"]
            or os.readlink("/proc/self/ns/pid") == os.environ["MF_PARENT_PID_NS"]):
        raise RuntimeError("Phase namespace mismatch")
    mount("-t", "proc", "-o", "ro,nodev,noexec,nosuid", "proc", tree / "proc")
    for name in ("null", "urandom", "random"):
        mount("--bind", "/dev/" + name, tree / "dev" / name)
    groups = []
    child_env = {}
    signer_phase = phase in ("signer", "sign")
    uid = SIGNER_UID if signer_phase else PHASE_UID
    if phase not in ("export", "upload"):
        os.unshare(os.CLONE_NEWNET)
    mount_phase_storage(root, tree, phase, uid)
    if phase in ("broker", "export"):
        mount("--bind", root / "ipc", tree / "run/moneyflow")
        mode = "ro" if phase == "export" else "rw"
        mount("-o", f"remount,bind,{mode},nosuid,nodev,noexec", tree / "run/moneyflow")
    if phase == "broker":
        # Never import credentials or route suggestions from the client.
        from production_backup import POLICY_SHA
        fd = os.open(root / "ram/policy.json", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as f:
            require(stat.S_ISREG(os.fstat(f.fileno()).st_mode))
            data = f.read(32769)
        require(hashlib.sha256(data).hexdigest() == (policy_sha or POLICY_SHA))
        child_env["MF_BROKER_SOURCE"] = json.loads(data)["source"].removeprefix("supabase:")
        sock = Path("/var/run/docker.sock")
        require(stat.S_ISSOCK(sock.stat().st_mode))
        groups = [sock.stat().st_gid]
        mount("--bind", sock, tree / "var/run/docker.sock")
        mount("--bind", "/usr/bin/docker", tree / "broker/docker")
        mount("-o", "remount,bind,ro,nodev,nosuid", tree / "broker/docker")
        with (tree / "broker/docker").open("rb") as f:
            require(hashlib.file_digest(f, "sha256").hexdigest() ==
                    expected.with_name("docker.sha256").read_text().strip())
    else:
        # These are private FIFOs owned by the trusted handoff process. The
        # phase never sees their host directory. Only this worker inherits them.
        for name, number, flags in (("credentials", 0, os.O_RDONLY), ("ready", 3, os.O_WRONLY)):
            fd = os.open(root / "control" / (phase + "." + name), flags | os.O_NOFOLLOW)
            require(stat.S_ISFIFO(os.fstat(fd).st_mode))
            if fd != number:
                os.dup2(fd, number)
                os.close(fd)
            os.set_inheritable(number, True)
    if public_fixture is not None:
        mount("--bind", public_fixture, tree / "broker/fixture.json")
        mount("-o", "remount,bind,ro,nodev,nosuid,noexec", tree / "broker/fixture.json")
    if store_socket is not None:
        require(phase == "upload" and public_fixture is not None and stat.S_ISSOCK(store_socket.lstat().st_mode))
        mount("--bind", store_socket, tree / "broker/store.sock")
    child_env["MF_EXPECTED_NET_NS"] = verify_network(phase, os.environ["MF_PARENT_NET_NS"], public_fixture is not None)
    seccomp = ctypes.CDLL("libseccomp.so.2")
    os.chroot(tree)
    os.chdir("/")
    os.setgroups(groups)
    os.setresgid(uid, uid, uid)
    os.setresuid(uid, uid, uid)
    libc = ctypes.CDLL(None, use_errno=True)
    require(libc.prctl(38, 1, 0, 0, 0) == 0)  # PR_SET_NO_NEW_PRIVS
    require(libc.prctl(65, 1, 0, 0, 0) == 0)  # PR_SET_MDWE / REFUSE_EXEC_GAIN
    lock_syscalls(seccomp)
    os.closerange(4 if phase != "broker" else 3, os.sysconf("SC_OPEN_MAX"))
    python = str(root / "sdk/bin/python")
    os.execve(python, [python, "-IB", worker, phase], {
        "MF_ROOT": str(root), "PATH": f"{root}/bin:/usr/bin:/bin",
        "MF_PARENT_MOUNT_NS": os.environ["MF_PARENT_MOUNT_NS"],
        "MF_PARENT_PID_NS": os.environ["MF_PARENT_PID_NS"],
        **child_env,
    })


if __name__ == "__main__":
    isolated(Path(sys.argv[1]), sys.argv[2])
