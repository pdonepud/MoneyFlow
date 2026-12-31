"""Validate the live sealed phase before accepting the one-shot credential handoff."""
import ctypes
import logging
import os
import re
from pathlib import Path
import stat
import struct
import subprocess
import sys

SCRIPT_DIR = str(Path(__file__).resolve().parent)
sys.path.insert(0, SCRIPT_DIR)
import production_backup as backup
import production_broker as broker
import production_seal as seal
import verify_production_python as runtime
sys.path.remove(SCRIPT_DIR)


NAMES = {"policy": ("MF_POLICY_B64",), "signer": ("MF_SIGNER_B64", "MF_POLICY_B64"), "sign": ("MF_EXPORT_COMMITMENT",),
         "export": ("SUPABASE_ACCESS_TOKEN", "SUPABASE_DB_PASSWORD"),
         "upload": ("MF_R2_ACCOUNT", "MF_WRITER_ID", "MF_WRITER_SECRET", "MF_READER_ID", "MF_READER_SECRET")}


def require(ok):
    if not ok:
        raise ValueError("Invalid isolated phase")


def dynamic_elf(path):
    with path.open("rb") as f:
        header = f.read(64)
        if header[:4] != b"\x7fELF":
            return False
        require(header[:6] == b"\x7fELF\x02\x01")
        offset = struct.unpack_from("<Q", header, 32)[0]
        size, count = struct.unpack_from("<HH", header, 54)
        require(size == 56 and count <= 256)
        f.seek(offset)
        return any(struct.unpack_from("<I", f.read(size))[0] == 2 for _ in range(count))


def native_closure(root, phase):
    libs = root / "python/usr/lib/x86_64-linux-gnu"
    loader = libs / "ld-linux-x86-64.so.2"
    files = [root / "python/usr/bin/python3.12.elf", *root.joinpath("tools").iterdir(),
             Path("/usr/bin/ssh-keygen"), Path("/bin/bash")]
    files.extend((root / "python/usr/lib/python3.12/lib-dynload").glob("*.so"))
    if phase == "broker":
        files.append(Path("/broker/docker"))
    for path in files:
        if dynamic_elf(path):
            subprocess.run([loader, "--inhibit-cache", "--library-path", libs, "--list", path],
                           stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                           env={}, timeout=10, check=True)


def validate(root, phase):
    uid = seal.SIGNER_UID if phase in ("signer", "sign") else seal.PHASE_UID
    require(os.getpid() == 1 and os.getresuid() == os.getresgid() == (uid,) * 3)
    import resource
    require(resource.getrlimit(resource.RLIMIT_CORE) == (0, 0))
    require(Path("/proc/sys/kernel/core_pattern").read_text() == "core\n")
    libc = ctypes.CDLL(None)
    require(libc.prctl(4, 0, 0, 0, 0) == 0 and libc.prctl(3, 0, 0, 0, 0) == 0)
    require(os.readlink("/proc/self/ns/mnt") != os.environ.pop("MF_PARENT_MOUNT_NS"))
    require(os.readlink("/proc/self/ns/pid") != os.environ.pop("MF_PARENT_PID_NS"))
    require(os.readlink("/proc/self/ns/net") == os.environ.pop("MF_EXPECTED_NET_NS"))
    status = dict(line.split(":", 1) for line in Path("/proc/self/status").read_text().splitlines())
    require(int(status["CapEff"], 16) == int(status["CapPrm"], 16) == int(status["CapAmb"], 16) == 0)
    require(int(status["NoNewPrivs"]) == 1 and int(status["Seccomp"]) == 2)
    require(ctypes.CDLL(None).prctl(66, 0, 0, 0, 0) & 1 == 1)
    require(os.statvfs("/").f_flag & os.ST_RDONLY)
    runtime.verify(root, True)
    helper = root / "bin/docker"
    require(helper.is_file() and not helper.is_symlink() and os.access(helper, os.X_OK))
    require(helper.read_bytes() == seal.shim_bytes(root))
    native_closure(root, phase)
    for directory in ("/usr/bin", "/bin", "/usr/local/bin"):
        require(all(not (Path(directory) / name).exists() for name in ("docker", "podman")))
    require(stat.S_ISSOCK(Path("/var/run/docker.sock").stat().st_mode) == (phase == "broker"))
    if phase != "broker":
        require(os.getgroups() == [] and not os.access("/broker/docker", os.X_OK))
        flags = os.statvfs(root / "ram").f_flag
        require(flags & os.ST_NOEXEC and flags & os.ST_NOSUID and flags & os.ST_NODEV)
        for fd in (0, 3):
            require(stat.S_ISFIFO(os.fstat(fd).st_mode))
    if phase == "export":
        cli = subprocess.run([root / "tools/supabase", "--version"], env={
            "HOME": str(root / "ram/home"), "TMPDIR": str(root / "ram/scratch"),
            "PATH": os.environ["PATH"],
        }, stdin=subprocess.DEVNULL, capture_output=True, timeout=20, check=True)
        require(cli.stdout.strip() == backup.backup.CLI_VERSION.encode())
        require(stat.S_ISSOCK(Path(broker.SOCKET).stat().st_mode))
        subprocess.run([helper, "image", "inspect", broker.docker.TAG], stdin=subprocess.DEVNULL,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True, timeout=20)


def read_handoff(fd, count):
    # Count and terminator are fixed for each phase. Rejection needs no EOF on
    # the operator's private FIFO, and unrelated children never inherit it.
    data = bytearray()
    while data.count(0) < count:
        chunk = os.read(fd, 4096)
        if not chunk or len(data) + len(chunk) > count * 32769:
            raise ValueError("Incomplete handoff")
        data.extend(chunk)
    fields = bytes(data).split(b"\0")
    require(len(fields) == count + 1 and fields[-1] == b"")
    require(all(0 < len(f) <= 32768 for f in fields[:-1]))
    return [f.decode("utf8") for f in fields[:-1]]


def execute(phase):
    logging.disable(logging.CRITICAL)
    root = Path(os.environ["MF_ROOT"])
    validate(root, phase)
    if phase == "broker":
        project = os.environ.pop("MF_BROKER_SOURCE")
        broker.listen(root.name, lambda env: broker.authorize_source(project, env), os.getuid())
        return
    names = NAMES[phase]
    if phase not in ("policy", "signer"):
        backup.trusted(root / "ram")
    if phase not in ("signer", "sign"):
        require(not (root / "ram/producer").exists() and not (root / "vault").exists())
    result_fd = os.dup(3) if phase in ("export", "sign", "upload") else None  # non-inheritable receipt endpoint
    os.write(3, b"READY\n")
    os.close(3)
    values = read_handoff(0, len(names))
    with open("/dev/null", "rb") as null:
        os.dup2(null.fileno(), 0)
    os.environ.update(zip(names, values))
    if result_fd is None:
        backup.main(phase)
    else:
        with os.fdopen(result_fd, "wb") as receipt:
            result = backup.main(phase)
            if phase == "upload":
                require(re.fullmatch(r"completed/[0-9a-f]{32} [0-9a-f]{64}", result))
                prefix = "PUBLISHED "
            else:
                require(backup.backup.HEX.fullmatch(result))
                prefix = "SIGNED " if phase == "sign" else "EXPORTED "
            receipt.write((prefix + result + "\n").encode("ascii"))


if __name__ == "__main__":
    os.umask(0o077)
    try:
        execute(sys.argv[1])
    except Exception:
        sys.exit("Isolated backup phase rejected")
