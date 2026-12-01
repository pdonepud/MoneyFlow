"""Check staged blobs or changed pull request blobs for backup or private-key material."""
import argparse
import os
import re
import subprocess
import sys
from pathlib import Path

from resources import child_env

ROOT = Path(__file__).resolve().parents[2]
MARKERS = re.compile(
    rb"(?m)^(?:age-encryption\.org/v1\r?$|-----BEGIN (?:[A-Z0-9 ]*PRIVATE KEY|AGE ENCRYPTED FILE)-----"
    rb"|AGE-SECRET-KEY-[A-Z0-9]+|-- PostgreSQL database (?:cluster )?dump"
    rb"|COPY (?:public|auth)\.[^\r\n]{1,2048} FROM stdin;)"
)


def sensitive(stream):
    prefix = stream.read(16384)
    if prefix.startswith(b"PGDMP") or (prefix.startswith(b"PK\x03\x04") and
            any(member in prefix for member in (b"roles.sql", b"schema.sql", b"data.sql"))):
        return True
    chunk = prefix
    tail = b""
    while chunk:
        if MARKERS.search(tail + chunk):
            return True
        tail = (tail + chunk)[-4096:]
        chunk = stream.read(65536)
    return False


def comparison(git, env, base, head):
    if base is None and head is None:
        return ["--cached"]
    for commit in (base, head):
        if not commit or not re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", commit):
            raise ValueError("Supply both full commit IDs")
        resolved = subprocess.check_output([*git, "rev-parse", "--verify", "--end-of-options",
            commit + "^{commit}"], env=env, stderr=subprocess.DEVNULL)
        if resolved.decode("ascii").strip() != commit:
            raise ValueError("Expected a commit object")
    # Compare the PR head to its fork point; reject incomplete or ambiguous history.
    if subprocess.check_output([*git, "rev-parse", "--is-shallow-repository"], env=env,
                               stderr=subprocess.DEVNULL).strip() != b"false":
        raise ValueError("Range scan requires full history")
    bases = subprocess.check_output([*git, "merge-base", "--all", base, head], env=env,
                                   stderr=subprocess.DEVNULL).splitlines()
    if len(bases) != 1:
        raise ValueError("Expected one merge base")
    return [bases[0].decode("ascii"), head]


def check(base=None, head=None):
    git = ["git", "--no-replace-objects", "-C", str(ROOT)]
    env = child_env()
    # Honor a hook's selected index only in staged mode.
    if base is None and head is None and "GIT_INDEX_FILE" in os.environ:
        env["GIT_INDEX_FILE"] = os.environ["GIT_INDEX_FILE"]
    revisions = comparison(git, env, base, head)
    diff = subprocess.check_output([*git, "diff", "--raw", "-z", "--no-abbrev", "--no-ext-diff", "--no-textconv",
        "--no-renames", "--diff-filter=ACMT", *revisions, "--", ".", ":(exclude)MoneyFlow", ":(exclude)MoneyFlow/**"],
        env=env, stderr=subprocess.DEVNULL)
    entries = diff.split(b"\0")[:-1]
    for header in entries[::2]:
        _, mode, _, oid, _ = header.split()
        if mode == b"160000":
            continue
        with subprocess.Popen([*git, "cat-file", "blob", oid.decode("ascii")], env=env,
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as proc:
            with proc.stdout as stream:
                if sensitive(stream):
                    proc.kill()
                    raise ValueError("Recognizable private key or backup material in staged content")
            if proc.wait():
                raise ValueError("Could not verify staged content")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base", help="Full PR base commit ID (requires --head)")
    parser.add_argument("--head", help="Full PR head commit ID (requires --base)")
    args = parser.parse_args()
    try:
        check(args.base, args.head)
    except (OSError, ValueError, subprocess.SubprocessError):
        sys.exit("Backup-material check failed. Review the selected comparison and blobs privately.")
