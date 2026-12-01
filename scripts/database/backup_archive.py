"""Private staging and versioned MoneyFlow backup format (Python 3.11+)."""
import hashlib
import json
import os
import re
import shutil
import stat
import struct
import subprocess
import tempfile
import zipfile
from datetime import datetime, timezone
from pathlib import Path

from resources import (DrillError, Limits, bounded_command, child_env, copy_limited, json_object,
                       regular, require_private, protect_scratch, utc)

ROOT = Path(__file__).resolve().parents[2]
DUMPS = ("roles.sql", "schema.sql", "data.sql")
LEGACY_FORMAT = "moneyflow-supabase-v1"
FORMAT = "moneyflow-supabase-v2"
CLI_VERSION = "3.4.0"
AGE_VERSION = "1.3.2"
HEX = re.compile(r"[0-9a-f]{64}")


def run(args, *, capture=False, stdin=None, env=None, cwd=None):
    # Diagnostics from CLI/psql can contain DSNs, COPY row contents or tokens.
    try:
        result = subprocess.run(args, stdin=stdin or subprocess.DEVNULL,
                                stdout=subprocess.PIPE if capture else subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL, env=child_env(env, tool=args[0]), cwd=cwd, check=True)
    except (OSError, subprocess.CalledProcessError) as exc:
        raise DrillError(f"{Path(args[0]).name} failed (exit {getattr(exc, 'returncode', 'unavailable')})") from None
    return result.stdout.decode("utf-8").strip() if capture else None


def checked_tool(name, version, override):
    executable = os.environ.get(override) or shutil.which(name)
    if not executable or not Path(executable).is_absolute():
        raise DrillError(f"Set {override} to the absolute path of {name} {version}")
    # The CLI may cache its version check relative to its working directory.
    with private_temp() as tmp:
        if run([executable, "--version"], capture=True, cwd=tmp).removeprefix("v") != version:
            raise DrillError(f"Expected {name} {version}")
    return executable


def external(path):
    """Reject traversal, sync roots, the checkout, links and Windows reparse points."""
    p = Path(path)
    if not p.is_absolute() or ".." in p.parts or p.is_relative_to(ROOT):
        raise DrillError("Use an absolute path outside the checkout without traversal")
    if os.name == "nt":
        for part in p.parts[1:]:
            if ":" in part or part.endswith((" ", ".")) or re.fullmatch(r"(CON|NUL|AUX|PRN|COM[1-9]|LPT[1-9])(\..*)?", part, re.I):
                raise DrillError("Unsafe Windows path component")
        if not re.fullmatch(r"[A-Za-z]:", p.drive):
            raise DrillError("Use a local drive")
    sync_dirs = [Path(v) for k, v in os.environ.items() if k.lower().startswith("onedrive") and v]
    if any(p.is_relative_to(root) for root in sync_dirs) or any(s.lower().startswith("onedrive") for s in p.parts):
        raise DrillError("Use a non-synchronized directory")
    for component in (*reversed(p.parents), p):
        try:
            info = component.lstat()
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise DrillError("Links and reparse points are unsafe here")
    return p


def private_temp(parent=None):
    root = external(parent or tempfile.gettempdir())
    if not root.is_dir():
        raise DrillError("Temporary parent must already exist")
    tmp = tempfile.TemporaryDirectory(prefix="moneyflow-dr-", dir=root)
    try:
        protect_scratch(Path(tmp.name))
        require_private(Path(tmp.name))
    except BaseException:
        tmp.cleanup()
        raise
    return tmp


def private_key(path):
    path = external(path)
    if regular(path).st_nlink != 1:
        raise DrillError("Private key must be an unshared regular file")
    require_private(path.parent)
    require_private(path)
    return path


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def recipient_key(value):
    if not re.fullmatch(r"age1[023456789acdefghjklmnpqrstuvwxyz]{58}", value or ""):
        raise DrillError("Supply an age X25519 public recipient")
    return value


def seal(stage, output, recipient, age, parity):
    if not HEX.fullmatch(parity):
        raise DrillError("Missing source catalog fingerprint")
    limits = Limits.configured()
    entries = {}
    for name in DUMPS:
        member = stage / name
        if not 0 < regular(member).st_size <= limits.member:
            raise DrillError(f"Missing or empty export: {name}")
        entries[name] = {"bytes": member.stat().st_size, "sha256": digest(member)}
    total = sum(entry["bytes"] for entry in entries.values())
    if total > min(limits.aggregate, zipfile.ZIP64_LIMIT - 16384):
        raise DrillError("Aggregate dump size exceeds limit")
    limits.space(stage, total, total + 16384)
    manifest = dict(format=FORMAT, cli=CLI_VERSION, age=AGE_VERSION, catalog_sha256=parity,
                    created_utc=datetime.now(timezone.utc).isoformat(), files=entries)
    archive = stage / "plaintext.zip"
    with zipfile.ZipFile(archive, "x", compression=zipfile.ZIP_STORED) as bundle:
        for name in DUMPS:
            bundle.write(stage / name, name)
        bundle.writestr("manifest.json", json.dumps(manifest, sort_keys=True))
    # Publish atomically on the destination filesystem; never replace an existing backup.
    with private_temp(output.parent) as tmp:
        encrypted = Path(tmp) / "sealed.age"
        used = total + archive.stat().st_size
        limit = min(limits.ciphertext, limits.scratch - used - 16384, shutil.disk_usage(tmp).free)
        if limit <= 0:
            raise DrillError("Insufficient encryption scratch space")
        bounded_command([age, "-r", recipient, archive], encrypted, limit)
        limits.recovery_bytes(regular(encrypted).st_size)
        checksum = digest(encrypted)
        os.link(encrypted, output)
    return checksum


def unpack(archive, stage, expected_format=FORMAT):
    limits = Limits.configured()
    size = regular(archive).st_size
    if not 22 <= size <= limits.ciphertext:
        raise DrillError("Invalid plaintext ZIP size")
    # Our stored ZIP writer emits four entries, no comments or multi-disk ZIP.
    # Bound the central directory before zipfile allocates its metadata.
    with archive.open("rb") as stream:
        if size >= 42:
            stream.seek(-42, 2)
            if stream.read(4) == b"PK\x06\x07":
                raise DrillError("ZIP64 backup directories are unsupported")
        stream.seek(-22, 2)
        magic, disk, start, count, total, cdsize, offset, comment = struct.unpack("<4s4H2IH", stream.read(22))
    if ((magic, disk, start, count, total, comment) != (b"PK\x05\x06", 0, 0, 4, 4, 0)
        or cdsize > 4096 or offset + cdsize != size - 22):
        raise DrillError("Invalid or incomplete backup directory")
    created = []
    try:
        with zipfile.ZipFile(archive) as bundle:
            if sorted(bundle.namelist()) != sorted((*DUMPS, "manifest.json")) or any(
                    i.compress_type != zipfile.ZIP_STORED or i.compress_size != i.file_size or
                    i.flag_bits & 1 or stat.S_IFMT(i.external_attr >> 16) not in (0, stat.S_IFREG) for i in bundle.infolist()):
                raise DrillError("Invalid or incomplete backup member set")
            if bundle.getinfo("manifest.json").file_size > 8192:
                raise DrillError("Invalid manifest size")
            manifest = json_object(bundle.read("manifest.json"))
            if (set(manifest) != {"format","cli","age","catalog_sha256","created_utc","files"}
                or manifest["format"] != expected_format or (manifest["cli"], manifest["age"]) != (CLI_VERSION, AGE_VERSION)):
                raise DrillError("Unsupported backup manifest")
            utc(manifest["created_utc"])
            parity, entries = manifest["catalog_sha256"], manifest["files"]
            if not isinstance(parity, str) or not HEX.fullmatch(parity) or not isinstance(entries, dict) or set(entries) != set(DUMPS):
                raise DrillError("Incomplete backup manifest")
            aggregate = 0
            for name in DUMPS:
                entry = entries[name]
                length = bundle.getinfo(name).file_size
                if (not isinstance(entry, dict) or set(entry) != {"bytes", "sha256"}
                    or type(entry["bytes"]) is not int or entry["bytes"] != length
                    or not 0 < length <= limits.member or not isinstance(entry["sha256"], str)
                    or not HEX.fullmatch(entry["sha256"])):
                    raise DrillError("Invalid member metadata")
                aggregate += length
            if aggregate > limits.aggregate:
                raise DrillError("Aggregate extraction limit exceeded")
            limits.space(stage, size, aggregate)
            for name in DUMPS:
                dest = stage / name
                with bundle.open(name) as src, dest.open("xb") as out:
                    created.append(dest)
                    copy_limited(src, out, entries[name]["bytes"])
                if digest(dest) != entries[name]["sha256"]:
                    raise DrillError(f"Integrity check failed for {name}")
            return parity
    except BaseException:
        for path in created:
            path.unlink(missing_ok=True)
        raise
