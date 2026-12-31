"""Credential-free fault injection on private per-case mounts of the disposable runner."""
import os
from pathlib import Path
import shutil
import subprocess
import sys

HERE = Path(__file__).resolve()
sys.path.insert(0, str(HERE.parents[1]))
import production_namespace as ns


def cases(root):
    job = root / "sealed" / root.relative_to("/")
    shim = job / "bin/docker"
    libs = job / "python/usr/lib/x86_64-linux-gnu"
    return {
        "missing-shim-after-prep": (shim, "missing"),
        "nonexecutable-shim": (shim, "mode"),
        "corrupted-shim": (shim, "corrupt"),
        "replaced-shim": (shim, "replace"),
        "invalid-shim-interpreter": (shim, "interpreter"),
        "missing-interpreter": (job / "python/usr/bin/python3.12.elf", "missing"),
        "missing-private-lib-host-present": (libs / "libz.so.1", "missing"),
        "altered-library": (libs / "libsqlite3.so.0", "corrupt"),
        "missing-transitive-after-prep": (libs / "libcrypto.so.3", "missing"),
    }


def injected(root, case):
    # This privileged test runs in a new PID/mount namespace. Never remount
    # the sealed filesystem writable or allow the fault to outlive this case.
    if os.getpid() != 1 or os.getuid() != 0:
        raise RuntimeError("Invalid fault context")
    if case == "wrong-phase-identity":
        import production_worker
        # This test process deliberately retains UID 0. It must be refused
        # before touching a FIFO, even inside a new PID namespace.
        try:
            production_worker.validate(root, "export")
        except ValueError as exc:
            if str(exc) == "Invalid isolated phase":
                return
            raise
        raise RuntimeError("Unexpected phase identity accepted")
    expected = "Sealed inventory mismatch"
    if case == "wrong-namespace":
        os.environ["MF_PARENT_MOUNT_NS"] = os.readlink("/proc/self/ns/mnt")
        expected = "Phase namespace mismatch"
    else:
        target, fault = cases(root)[case]
        if not target.exists():
            raise RuntimeError("Fault target missing at baseline")
        if case == "missing-private-lib-host-present" and not Path("/usr/lib/x86_64-linux-gnu/libz.so.1").exists():
            raise RuntimeError("Expected compatible host library")
        directory = root / "fixture/fault-copy"
        shutil.copytree(target.parent, directory, symlinks=True)
        # Preserve original owner/mode throughout the copied directory. Only
        # the explicitly injected path should differ from the approved tree.
        for path in [directory, *directory.rglob("*")]:
            os.chown(path, 0, 0, follow_symlinks=False)
        victim = directory / target.name
        if fault == "mode":
            victim.chmod(0o600)
        else:
            victim.unlink()
            if fault != "missing":
                content = {"interpreter": b"#!/missing/interpreter\n",
                           "corrupt": b"damaged fixture", "replace": b"#!/bin/bash\nexit 97\n"}[fault]
                victim.write_bytes(content)
                victim.chmod(0o700)
                os.chown(victim, 0, 0)
        ns.mount("--bind", directory, target.parent)
        ns.mount("-o", "remount,bind,ro,nosuid,nodev", target.parent)
    try:
        ns.isolated(root, "export")
    except RuntimeError as exc:
        if str(exc) != expected:
            raise
        return
    raise RuntimeError("Fault accepted")


def run(root):
    # Use the same clock as the local daemon. Inspect create/start events as
    # well as inventories, so a removed short-lived container cannot hide.
    begin = subprocess.check_output(["date", "-u", "+%Y-%m-%dT%H:%M:%S.%NZ"], text=True).strip()
    env = [f"MF_PARENT_{name}_NS={os.readlink('/proc/self/ns/'+key)}"
           for name, key in (("MOUNT", "mnt"), ("PID", "pid"))]
    for case in [*cases(root), "wrong-namespace", "wrong-phase-identity"]:
        # No producer, credentials, Docker capability or FIFO writer is supplied.
        try:
            subprocess.run(["sudo", "-n", "env", *env, "/usr/bin/unshare", "--mount", "--pid", "--fork",
                            "--kill-child", "--propagation", "private", "/usr/bin/python3", "-IB",
                            HERE, root, case], timeout=90, check=True)
        finally:
            subprocess.run(["sudo", "-n", "rm", "-rf", "--one-file-system", "--",
                            root / "fixture/fault-copy"], check=True)
        print(f"Pre-release rejection verified: {case}", flush=True)
    end = subprocess.check_output(["date", "-u", "+%Y-%m-%dT%H:%M:%S.%NZ"], text=True).strip()
    events = subprocess.check_output(["/usr/bin/docker", "events", "--since", begin, "--until", end,
                                      "--filter", "type=container", "--filter", "event=create",
                                      "--filter", "event=start", "--format", "{{.Action}}"], timeout=20)
    if events.strip():
        raise RuntimeError("Unexpected container activity during pre-release rejections")
    print("No container creation or start during the pre-release faults")


if __name__ == "__main__":
    root = Path(sys.argv[1])
    if len(sys.argv) == 2:
        run(root)
    else:
        injected(root, sys.argv[2])
