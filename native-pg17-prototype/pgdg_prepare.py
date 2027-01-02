"""Authenticate and extract the reviewed PGDG package payload as an unprivileged user."""
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
import gzip
import hashlib
import io
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
from urllib.request import urlopen

BASE = "https://apt.postgresql.org/pub/repos/apt/"
KEY = "https://www.postgresql.org/media/keys/ACCC4CF8.asc"
INDEX = "main/binary-amd64/Packages.gz"
LOCK = Path(__file__).with_name("pgdg-lock.json")
NATIVE_ENV = {"PATH": "/usr/bin:/bin", "HOME": "/nonexistent", "LC_ALL": "C"}
LIBDIR = Path("usr/lib/x86_64-linux-gnu")
BINDIR = Path("usr/lib/postgresql/17/bin")
SHAREDIR = Path("usr/share/postgresql/17")
LIBPQ = LIBDIR / "libpq.so.5.18"


class PreparationError(Exception):
    pass


def require(condition, reason):
    if not condition:
        raise PreparationError(reason)


def digest(data):
    return hashlib.sha256(data).hexdigest()


def get_lock():
    return json.loads(LOCK.read_bytes())


def download(url, limit):
    with urlopen(url, timeout=15) as response:
        require(response.geturl() == url, "unexpected_download_redirect")
        content = response.read(limit + 1)
    require(0 < len(content) <= limit, "download_size")
    return content


def checked_command(args, *, env=NATIVE_ENV, timeout=20):
    result = subprocess.run(args, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                            stderr=subprocess.DEVNULL, timeout=timeout, check=False)
    require(result.returncode == 0, "tool_failed")
    return result.stdout


def signed_index_entry(release, now):
    headers, hashes = release.decode("utf-8").split("\nSHA256:\n", 1)
    fields = dict(re.findall(r"^([A-Za-z-]+): (.+)$", headers, re.M))
    require(fields.get("Origin") == "apt.postgresql.org" and fields.get("Suite") == "noble-pgdg"
            and fields.get("Codename") == "noble-pgdg"
            and "amd64" in fields.get("Architectures", "").split(), "release_identity")
    signed_date = parsedate_to_datetime(fields["Date"])
    require(now - timedelta(days=14) <= signed_date <= now + timedelta(minutes=5), "release_date")
    if "Valid-Until" in fields:
        require(now <= parsedate_to_datetime(fields["Valid-Until"]), "release_expired")
    section = hashes.split("\nSHA512:", 1)[0]
    matches = re.findall(rf"^ ([a-f0-9]{{64}}) ([0-9]+) {re.escape(INDEX)}$", section, re.M)
    require(len(matches) == 1, "index_record")
    expected, size = matches[0]
    require(0 < int(size) <= 4 * 1024 * 1024, "index_size")
    return expected, int(size)


def verify_records(data, pins):
    with gzip.GzipFile(fileobj=io.BytesIO(data)) as uncompressed:
        raw = uncompressed.read(40 * 1024 * 1024 + 1)
    require(len(raw) <= 40 * 1024 * 1024, "uncompressed_index_size")
    seen = set()
    for stanza in raw.decode("utf-8").split("\n\n"):
        fields = dict(re.findall(r"^([A-Za-z0-9-]+): (.*)$", stanza, re.M))
        name = fields.get("Package")
        pin = pins.get(name)
        if pin is None or fields.get("Version") != pin["Version"]:
            continue
        require(name not in seen and all(fields.get(key) == value for key, value in pin.items()),
                "package_record_mismatch")
        seen.add(name)
    require(seen == set(pins), "locked_package_missing")


def verify_archive(raw, pin):
    require(len(raw) == int(pin["Size"]) and digest(raw) == pin["SHA256"], "archive_hash")


def checkpoint(name):
    print(json.dumps({"phase": name, "status": "started"}), flush=True)


def prepare(workspace):
    require(sys.platform == "linux" and os.geteuid() != 0, "runner_identity")
    require(workspace.is_absolute() and workspace.resolve(strict=True) == workspace
            and workspace.stat().st_uid == os.geteuid()
            and stat.S_IMODE(workspace.stat().st_mode) == 0o700
            and not any(workspace.iterdir()), "private_workspace")
    require(checked_command(["/usr/bin/dpkg", "--print-architecture"]).strip() == b"amd64",
            "runner_architecture")
    os_release = Path("/etc/os-release").read_text().splitlines()
    require("ID=ubuntu" in os_release and "VERSION_CODENAME=noble" in os_release, "runner_release")

    lock = get_lock()
    checkpoint("pgdg.signature")
    auth = workspace / "verification"
    auth.mkdir(mode=0o700)
    key = auth / "pgdg.asc"
    keyring = auth / "pgdg.gpg"
    key.write_bytes(download(KEY, 65536))
    require(digest(key.read_bytes()) == lock["key_sha256"], "signing_key_hash")
    checked_command(["/usr/bin/gpg", "--no-options", "--homedir", auth, "--batch", "--dearmor",
                     "--output", keyring, key])
    prefix = f"dists/{lock['suite']}/"
    signed = auth / "InRelease"
    signed.write_bytes(download(BASE + prefix + "InRelease", 1024 * 1024))
    release = auth / "Release"
    stamps = checked_command(["/usr/bin/gpgv", "--homedir", auth, "--keyring", keyring,
                              "--status-fd", "1", "--output", release, signed]).decode("ascii")
    signatures = [line.split() for line in stamps.splitlines() if line.startswith("[GNUPG:] VALIDSIG ")]
    require(len(signatures) == 1 and signatures[0][2] == lock["key_fingerprint"]
            and signatures[0][9] in {"8", "9", "10"}, "release_signature")
    checkpoint("pgdg.signed_index")
    wanted_hash, size = signed_index_entry(release.read_bytes(), datetime.now(timezone.utc))
    # Fetch the by-hash object when advertised, avoiding a Release/index mirror race.
    by_hash = b"\nAcquire-By-Hash: yes\n" in release.read_bytes()
    index_path = f"main/binary-amd64/by-hash/SHA256/{wanted_hash}" if by_hash else INDEX
    index = download(BASE + prefix + index_path, size)
    require(len(index) == size and digest(index) == wanted_hash, "package_index_hash")
    verify_records(index, lock["packages"])

    checkpoint("pgdg.archive_bytes")
    archives = []
    for name, pin in lock["packages"].items():
        path = pin["Filename"]
        require(re.fullmatch(r"pool/main/p/[A-Za-z0-9.+_-]+/[A-Za-z0-9.+_-]+_amd64\.deb", path)
                and pin["Architecture"] == "amd64" and 0 < int(pin["Size"]) <= 20 * 1024 * 1024,
                "archive_path_or_size")
        raw = download(BASE + path, int(pin["Size"]))
        verify_archive(raw, pin)
        archive = auth / Path(path).name
        archive.write_bytes(raw)
        archives.append(archive)
    checkpoint("pgdg.data_extraction")
    payload = workspace / "payload"
    payload.mkdir(mode=0o700)
    for archive in archives:
        # Data tar extraction only. No package installation, maintainer scripts,
        # postgresql-common wrappers, system units, or system ldconfig changes.
        checked_command(["/usr/bin/dpkg-deb", "--extract", archive, payload], timeout=30)
    print(json.dumps({"phase":"package_payload", "status":"verified",
                      "inrelease_sha256":digest(signed.read_bytes()), "index_sha256":wanted_hash,
                      "packages":{name: {"version":pin["Version"], "sha256":pin["SHA256"]}
                                  for name, pin in lock["packages"].items()}}), flush=True)


def verify_runtime(payload):
    lock = get_lock()
    payload = payload.resolve(strict=True)
    private_libpq = payload / LIBPQ
    expected_bins = {payload / path for path in lock["elf"] if Path(path).parent == BINDIR}
    require(len(expected_bins) == 5 and expected_bins == {payload / BINDIR / name for name in
            ("initdb", "postgres", "psql", "pg_dump", "pg_dumpall")}, "locked_executables")
    for path, info in lock["elf"].items():
        installed = payload / path
        require(installed.resolve(strict=True) == installed and stat.S_ISREG(installed.lstat().st_mode)
                and digest(installed.read_bytes()) == info["sha256"], "extracted_elf_hash")
    require((payload / LIBDIR / "libpq.so.5").resolve(strict=True) == private_libpq, "libpq_soname")
    env = {**NATIVE_ENV, "LD_LIBRARY_PATH": str(payload / LIBDIR)}
    allowed = Path("/usr/lib/x86_64-linux-gnu")
    for tool in sorted(expected_bins):
        lines = checked_command(["/usr/bin/ldd", tool], env=env).decode("ascii").splitlines()
        mappings = parse_ldd(lines)
        needed = lock["elf"][tool.relative_to(payload).as_posix()]["needed"]
        require(all(name in mappings for name in needed), "native_dependency_inventory")
        if "libpq.so.5" in needed:
            require(mappings.get("libpq.so.5") == private_libpq, "host_libpq_fallback")
        for library in mappings.values():
            require(library == private_libpq or library.is_relative_to(allowed), "unexpected_loader_path")
    share = payload / SHAREDIR
    for name in ("postgres.bki", "postgresql.conf.sample", "pg_hba.conf.sample"):
        item = share / name
        require(item.resolve(strict=True) == item and stat.S_ISREG(item.lstat().st_mode),
                "bootstrap_share_missing")
    return payload / BINDIR, payload / LIBDIR, share


def parse_ldd(lines):
    mappings = {}
    for line in lines:
        line = line.strip()
        if re.fullmatch(r"linux-vdso\.so\.1 \(0x[0-9a-f]+\)", line):
            continue
        match = re.fullmatch(r"(?:(\S+) => )?(/\S+) \(0x[0-9a-f]+\)", line)
        require(match is not None, "unresolved_native_library")
        name, path = match.groups()
        target = Path(path).resolve(strict=True)
        name = name or Path(path).name
        require(name not in mappings and target.is_file(), "invalid_native_mapping")
        mappings[name] = target
    require("ld-linux-x86-64.so.2" in mappings, "loader_missing")
    return mappings


if __name__ == "__main__":
    os.umask(0o077)
    try:
        require(len(sys.argv) == 2, "workspace_argument")
        prepare(Path(sys.argv[1]))
    except (PreparationError, OSError, ValueError, KeyError, subprocess.SubprocessError) as error:
        category = str(error) if isinstance(error, PreparationError) else type(error).__name__
        print(f"PGDG preparation failed: {category}", file=sys.stderr)
        sys.exit(1)
