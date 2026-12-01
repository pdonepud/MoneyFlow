"""Bounded recovery I/O, private working files and explicit child environments."""
import json
import os
import shutil
import stat
import subprocess
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path


class DrillError(Exception):
    pass


def child_env(extra=None, *, tool=None):
    names = ("PATH", "SystemRoot", "WINDIR", "COMSPEC", "PATHEXT", "TEMP", "TMP", "TMPDIR",
             "HOME", "USERPROFILE", "LOCALAPPDATA", "APPDATA", "LANG", "LC_ALL")
    if tool and Path(tool).stem.lower() == "ssh-keygen" and os.name == "nt":
        names += ("ProgramData",)
    env = {k: os.environ[k] for k in names if k in os.environ}
    env.update(extra or {})
    return env


@dataclass(frozen=True)
class Limits:
    ciphertext: int
    member: int
    aggregate: int
    scratch: int

    @classmethod
    def configured(cls):
        values = []
        for key, default_mib in (("CIPHERTEXT", 512), ("MEMBER", 384), ("AGGREGATE", 512), ("SCRATCH", 2048)):
            raw = os.environ.get("MONEYFLOW_MAX_" + key + "_BYTES", str(default_mib << 20))
            if not raw.isascii() or not raw.isdecimal() or len(raw) > 16 or not 0 < int(raw) <= 2**50:
                raise DrillError("Invalid positive byte limit for " + key)
            values.append(int(raw))
        return cls(*values)

    def recovery_bytes(self, ciphertext_size):
        if not 0 < ciphertext_size <= self.ciphertext:
            raise DrillError("Ciphertext size exceeds limit")
        # Private ciphertext, stored ZIP, extracted SQL, restore script and fixed metadata.
        required = 4 * ciphertext_size + (1 << 20)
        if required > self.scratch:
            raise DrillError("Ciphertext exceeds configured recovery scratch budget")
        return required

    def space(self, directory, used, additional):
        if additional < 0 or used + additional > self.scratch or shutil.disk_usage(directory).free < additional:
            raise DrillError("Insufficient scratch budget or free disk space")


def regular(path):
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        raise DrillError("Expected an ordinary local file")
    return info


@contextmanager
def open_regular(path):
    before = regular(path)
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
    with os.fdopen(os.open(path, flags), "rb") as stream:
        if not os.path.samestat(before, os.fstat(stream.fileno())):
            raise DrillError("Input file changed during open")
        yield stream


def copy_limited(src, dst, limit):
    written = 0
    while True:
        block = src.read(min(1024 * 1024, limit - written + 1))
        if not block:
            return written
        written += len(block)
        if written > limit:
            raise DrillError("File exceeds its byte limit")
        dst.write(block)


def bounded_command(args, output, limit, *, cwd=None, env=None):
    # Drain stdout before wait; never forward a partially generated file on failure.
    created = False
    try:
        with output.open("xb") as dst:
            created = True
            with subprocess.Popen(args, stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, cwd=cwd, env=child_env(env)) as proc:
                try:
                    with proc.stdout as src:
                        size = copy_limited(src, dst, limit)
                    if proc.wait() != 0:
                        raise DrillError(f"{Path(args[0]).name} failed")
                    return size
                finally:
                    if proc.poll() is None:
                        proc.kill()
    except BaseException as exc:
        if created:
            output.unlink(missing_ok=True)
        if isinstance(exc, OSError):
            raise DrillError("Could not run bounded file operation") from None
        raise


def json_object(raw):
    def unique(pairs):
        result = dict(pairs)
        if len(pairs) != len(result):
            raise DrillError("Duplicate metadata field")
        return result
    try:
        item = json.loads(raw, object_pairs_hook=unique)
    except (UnicodeError, ValueError, RecursionError):
        raise DrillError("Malformed JSON metadata") from None
    if not isinstance(item, dict):
        raise DrillError("Expected a metadata object")
    return item


def utc(value):
    if not isinstance(value, str):
        raise DrillError("Expected UTC timestamp")
    try:
        ts = datetime.fromisoformat(value)
    except ValueError:
        raise DrillError("Malformed UTC timestamp") from None
    if ts.utcoffset() != timezone.utc.utcoffset(None):
        raise DrillError("Expected UTC timestamp")
    return ts


# Resolve SIDs, independently of Windows account names or locale. Restrict files
# and scratch to the owner, SYSTEM and local administrators. Fail closed on ACL errors.
ACL_CHECK = """
$ErrorActionPreference='Stop'
$a=Get-Acl -LiteralPath $env:MF_CHECK_PATH
$s=[System.Security.Principal.SecurityIdentifier]
$me=[System.Security.Principal.WindowsIdentity]::GetCurrent().User.Value
$trusted=@($me,'S-1-5-18','S-1-5-32-544')
if($a.GetOwner($s).Value -notin $trusted -or $null -eq $a.GetSecurityDescriptorSddlForm('Access') -or
   $a.GetSecurityDescriptorSddlForm('Access') -match 'NO_ACCESS_CONTROL'){exit 1}
foreach($ace in $a.GetAccessRules($true,$true,$s)){
  if($ace.AccessControlType -eq 'Allow' -and $ace.IdentityReference.Value -notin $trusted){exit 1}
}
"""


def protect_scratch(path):
    # Only called on a newly created empty directory before creating any secrets.
    if os.name != "nt":
        return
    ps = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
    command = """
$ErrorActionPreference='Stop'
$d=New-Object System.Security.AccessControl.DirectorySecurity
$me=[System.Security.Principal.WindowsIdentity]::GetCurrent().User
$d.SetAccessRuleProtection($true,$false)
$d.AddAccessRule([System.Security.AccessControl.FileSystemAccessRule]::new($me,'FullControl','ContainerInherit,ObjectInherit','None','Allow'))
[IO.Directory]::SetAccessControl($env:MF_CHECK_PATH,$d)
"""
    result = subprocess.run([ps, "-NoProfile", "-NonInteractive", "-Command", command],
                            env=child_env({"MF_CHECK_PATH":str(path)}), stdin=subprocess.DEVNULL,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    if result.returncode:
        raise DrillError("Cannot establish private scratch directory")


def require_private(path):
    if os.name == "nt":
        ps = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
        result = subprocess.run([ps, "-NoProfile", "-NonInteractive", "-Command", ACL_CHECK],
                                env=child_env({"MF_CHECK_PATH": str(path)}), stdin=subprocess.DEVNULL,
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        if result.returncode:
            raise DrillError("Private file or directory ACL required")
    else:
        info = path.stat()
        if info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise DrillError("Private, operator-owned file or directory required")
