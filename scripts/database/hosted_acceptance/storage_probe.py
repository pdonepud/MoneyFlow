"""Linux kernel test of the shared production mount selection, using a nonsecret sentinel."""
import os
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import production_namespace as ns
from production_seal import PHASE_UID, SIGNER_UID


def check(root):
    if (os.getpid() != 1 or os.getuid() != 0 or list(root.iterdir())
            or os.readlink("/proc/self/ns/mnt") == os.environ["PARENT_NS"]):
        raise ValueError("Expected empty scratch in private mount/PID namespaces")
    flags = "noswap,nodev,nosuid,noexec"
    ns.mount("-t", "tmpfs", "-o", flags + ",size=4m", "tmpfs", root)
    tree = root / "sealed"
    job = tree / root.relative_to("/")
    # The synthetic chroot has the same traversable public ancestry as the sealed runtime.
    os.umask(0o022)
    job.mkdir(parents=True)
    for name in ("ram", "outbox", "attestation"):
        (job / name).mkdir()
    for name, uid, gid, mode in (("ram", PHASE_UID, PHASE_UID, "0700"),
                                  ("vault", SIGNER_UID, SIGNER_UID, "0700"),
                                  ("outbox", PHASE_UID, SIGNER_UID, "2750"),
                                  ("attestation", SIGNER_UID, PHASE_UID, "2750")):
        dest = root / name
        dest.mkdir()
        ns.mount("-t", "tmpfs", "-o", f"{flags},size=1m,mode={mode},uid={uid},gid={gid}", "tmpfs", dest)
    key = root / "vault/producer"
    key.write_bytes(b"disposable visibility marker")
    key.chmod(0o600)
    os.chown(key, SIGNER_UID, SIGNER_UID)
    simulated_host = os.readlink("/proc/self/ns/net")
    for phase in ("signer", "export", "broker", "sign", "upload"):
        if phase in ("sign", "upload"):
            name = "outbox" if phase == "sign" else "attestation"
            ns.mount("-t", "tmpfs", "-o", "remount,ro," + flags, "tmpfs", root / name)
        child = os.fork()
        if not child:
            try:
                os.unshare(os.CLONE_NEWNS)
                ns.mount("--make-rprivate", "/")
                signer = phase in ("signer", "sign")
                uid = SIGNER_UID if signer else PHASE_UID
                if phase not in ("export", "upload"):
                    os.unshare(os.CLONE_NEWNET)
                ns.verify_network(phase, simulated_host, False)
                if phase == "export":
                    try:
                        ns.verify_network(phase, simulated_host, True)
                    except RuntimeError:
                        pass
                    else:
                        raise ValueError("Synthetic export accepted a shared network")
                ns.mount_phase_storage(root, tree, phase, uid)
                os.chroot(tree)
                os.chdir("/")
                os.setgroups([])
                os.setresgid(uid, uid, uid)
                os.setresuid(uid, uid, uid)
                if (root / "vault").exists():
                    raise ValueError("Host vault path visible")
                try:
                    value = (root / "ram/producer").read_bytes()
                except (FileNotFoundError, PermissionError):
                    if signer:
                        raise
                else:
                    if not signer or value != b"disposable visibility marker":
                        raise ValueError("Incorrect key visibility")
                if phase in ("sign", "upload") and not os.statvfs(root / "outbox").f_flag & os.ST_RDONLY:
                    raise ValueError("Writable signing input")
                os._exit(0)
            except BaseException:
                os._exit(1)
        if os.waitpid(child, 0)[1] != 0:
            raise ValueError("Storage boundary failed for " + phase)
    print("Verified five real UID and mount views, network selection and wrong-network rejection")


if __name__ == "__main__":
    check(Path(sys.argv[1]))
