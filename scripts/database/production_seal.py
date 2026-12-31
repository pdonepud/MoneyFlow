"""Build and inventory the credential-free job root. Called on the trusted Linux host."""
import hashlib
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile


SCRIPTS = Path(__file__).resolve().parent
PHASE_UID = 61031
SIGNER_UID = 61032
FILES = ("production_backup.py", "production_worker.py", "verify_production_python.py",
         "production_broker.py", "production_docker.py", "production_seal.py", "backup.py", "backup_archive.py",
         "resources.py", "recovery_target.py", "provenance.py", "r2_backup.py",
         "verify_permissions.sql", "catalog.sql")
SNAPSHOT = "https://snapshot.ubuntu.com/ubuntu/20261223T000000Z/pool/main/"
# Noble InRelease -> main/binary-amd64/Packages.xz -> archive SHA-256.
PACKAGES = (
    ("b/bash/bash_5.2.21-2ubuntu4_amd64.deb",
     "73de311a21e094e29ac01527d2b52226cc87fde0a5b57032902251b426d92c66",
     "usr/bin/bash", "bin/bash"),
    ("o/openssh/openssh-client_9.6p1-3ubuntu13.20_amd64.deb",
     "5fb4429e9eff60a5b4ddb68ccf0c46ee67066b445794ede5fe181e64c4a8b795",
     "usr/bin/ssh-keygen", "usr/bin/ssh-keygen"),
    ("libs/libselinux/libselinux1_3.5-2ubuntu2.1_amd64.deb",
     "6abaa6c26f46ef17764c4a753e0e84de1cdadde5634fd2987621fdc617988d19",
     "usr/lib/x86_64-linux-gnu/libselinux.so.1", "libselinux.so.1"),
    ("p/pcre2/libpcre2-8-0_10.42-4ubuntu2.2_amd64.deb",
     "f41da7cb7e979d6b037ea92650c72ec8ec532ec3c93aa8d5b997207de56695ea",
     "usr/lib/x86_64-linux-gnu/libpcre2-8.so.0.11.2", "libpcre2-8.so.0"),
)


def sha(path):
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def tree_digest(tree):
    """Cover names, types, modes, ownership, symlink targets and regular file bytes."""
    digest = hashlib.sha256()
    def unreadable(error):
        raise error
    info = tree.lstat()
    if not stat.S_ISDIR(info.st_mode):
        raise ValueError("Expected a sealed directory")
    digest.update(f"{info.st_mode}:{info.st_uid}:{info.st_gid}\n".encode())
    for dirpath, dirs, files in os.walk(tree, followlinks=False, onerror=unreadable):
        dirs.sort()
        for name in sorted(dirs + files):
            p = Path(dirpath) / name
            st = p.lstat()
            if stat.S_ISLNK(st.st_mode):
                content = os.readlink(p)
            elif stat.S_ISREG(st.st_mode):
                content = sha(p)
            elif stat.S_ISDIR(st.st_mode):
                content = ""
            else:
                raise ValueError("Unexpected runtime object")
            digest.update(json.dumps([str(p.relative_to(tree)), st.st_mode, st.st_uid,
                                      st.st_gid, content], separators=(",", ":")).encode() + b"\n")
    return digest.hexdigest()


def install_archive_member(directory, package, tree, libs):
    url, expected, member, dest = package
    deb, tar = directory / "package.deb", directory / "members.tar"
    subprocess.run(["curl", "--proto", "=https", "--tlsv1.2", "-fsSL", "--retry", "3",
                    SNAPSHOT + url, "-o", deb], check=True)
    if sha(deb) != expected:
        raise ValueError("Native tool archive mismatch")
    with tar.open("wb") as f:
        subprocess.run(["dpkg-deb", "--fsys-tarfile", deb], stdout=f, check=True)
    target = tree / dest if "/" in dest else libs / dest
    with tarfile.open(tar) as archive:
        obj = archive.getmember("./" + member)
        if not obj.isfile():
            raise ValueError("Native tool member is not a regular file")
        with target.open("xb") as output, archive.extractfile(obj) as source:
            shutil.copyfileobj(source, output)
    target.chmod(0o755)


def shim_bytes(root):
    return (f"#!{root}/sdk/bin/python -IB\n"
            "import sys\nsys.path.insert(0,'/opt/moneyflow/scripts/database')\n"
            "from production_broker import shim\n"
            "try: shim(sys.argv[1:])\nexcept Exception: sys.exit(1)\n").encode()


def build(root):
    tree = root / "sealed"
    job = tree / root.relative_to("/")
    libs = job / "python/usr/lib/x86_64-linux-gnu"
    scripts = tree / "opt/moneyflow/scripts/database"
    for d in ("bin", "usr/bin", "usr/lib", "lib64", "dev", "proc", "etc/ssl/certs",
              "run/moneyflow", "broker", "var/run"):
        (tree / d).mkdir(parents=True, exist_ok=True)
    for d in ("ram", "outbox", "attestation", "bin", "tools", "python/usr/bin", "python/usr/lib"):
        (job / d).mkdir(parents=True, exist_ok=True)
    job.chmod(0o700)
    scripts.mkdir(parents=True)
    for f in FILES:
        shutil.copyfile(SCRIPTS / f, scripts / f)
    for name in ("x86_64-linux-gnu", "python3.12"):
        shutil.copytree(root / "python/usr/lib" / name, job / "python/usr/lib" / name, symlinks=True)
    for name in ("python3.12", "python3.12.elf", "python3"):
        shutil.copy2(root / "python/usr/bin" / name, job / "python/usr/bin" / name, follow_symlinks=False)
    shutil.copytree(root / "sdk", job / "sdk", symlinks=True)
    for name in ("age", "supabase", "age-keygen"):
        shutil.copy2(root / "tools" / name, job / "tools" / name)
    # The kernel resolves these absolute paths inside the new root. Publish no
    # default host library or executable directory and no system Docker/Podman.
    inner = root / "python/usr/lib/x86_64-linux-gnu"
    (tree / "lib64/ld-linux-x86-64.so.2").symlink_to(inner / "ld-linux-x86-64.so.2")
    (tree / "usr/lib/x86_64-linux-gnu").symlink_to(inner)
    (tree / "lib").symlink_to("usr/lib")
    with tempfile.TemporaryDirectory(dir=root / "tools") as tmp:
        for pkg in PACKAGES:
            install_archive_member(Path(tmp), pkg, tree, libs)
    shim = job / "bin/docker"
    shim.write_bytes(shim_bytes(root))
    shim.chmod(0o755)
    # Mount destinations. Only the separate broker receives the daemon capability.
    for name in ("dev/null", "dev/urandom", "dev/random", "broker/docker", "var/run/docker.sock"):
        (tree / name).touch()
    (tree / "etc/passwd").write_text(f"phase:x:{PHASE_UID}:{PHASE_UID}::/nonexistent:/bin/false\n"
                                   f"signer:x:{SIGNER_UID}:{SIGNER_UID}::/nonexistent:/bin/false\n")
    (tree / "etc/group").write_text(f"phase:x:{PHASE_UID}:\n")
    (tree / "etc/nsswitch.conf").write_text("hosts: files dns\n")
    for name in ("resolv.conf", "hosts"):
        shutil.copyfile(Path("/etc") / name, tree / "etc" / name)
    # Use the CA bundle shipped in the already hash-verified botocore wheel.
    shutil.copyfile(job / "sdk/lib/python3.12/site-packages/botocore/cacert.pem",
                    tree / "etc/ssl/certs/ca-certificates.crt")
    # Preparation is credential-free. Ownership is fixed before the kernel
    # freezes the entire tmpfs superblock. No second writable mount is made.


if __name__ == "__main__":
    build(Path(sys.argv[1]))
