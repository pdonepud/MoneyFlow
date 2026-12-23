"""Fixed-phase entry point for the protected GitHub-hosted production backup job."""
import base64
from contextlib import ExitStack, closing
import hashlib
import logging
import os
from pathlib import Path
import re
import shutil
import sys
from types import SimpleNamespace
import uuid

import backup
import provenance
import r2_backup as r2
from backup_archive import digest, external, private_key, run
from resources import DrillError, require_private


POLICY_SHA = "9cb65bda90386b6b27a66292d8dbb2c7feadb0ae1b786199003ab365341d97b5"
SIGNER_FP = "SHA256:a41+fht9YFmI+a6XWhSIRCX9qvmJ6UUgFw71kQqQKa4"


def take(name):
    value = os.environ.pop(name, "")
    if not value or len(value) > 32768:
        raise DrillError("Missing or oversized protected handoff")
    return value


def write_private(path, data):
    with os.fdopen(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "wb") as f:
        f.write(data)


def trusted(ram):
    path = ram / "policy.json"
    if digest(path) != POLICY_SHA:
        raise DrillError("Unapproved policy bytes")
    policy = provenance.policy_at(path, ram / "objects/backup.age")
    key = policy["producer_key"].split()[1]
    fp = base64.b64encode(hashlib.sha256(base64.b64decode(key, validate=True)).digest())
    if not policy["source"].startswith("supabase:") or "SHA256:" + fp.decode().rstrip("=") != SIGNER_FP:
        raise DrillError("Unapproved source or signer")
    return policy


def verify_key(path, policy):
    public = run(["ssh-keygen", "-y", "-P", "", "-f", private_key(path)], capture=True)
    if " ".join(public.split()[:2]) != policy["producer_key"]:
        raise DrillError("Signing identity mismatch")


def signer(ram):
    policy = trusted(ram)
    raw = base64.b64decode(take("MF_SIGNER_B64"), validate=True)
    path = ram / "producer"
    write_private(path, raw)
    try:
        verify_key(path, policy)
    except BaseException:
        path.unlink()
        raise


def export(ram):
    path = ram / "producer"
    try:
        policy = trusted(ram)
        verify_key(path, policy)
        for name in ("SUPABASE_ACCESS_TOKEN", "SUPABASE_DB_PASSWORD"):
            if not os.environ.get(name):
                raise DrillError("Missing database credential")
        os.environ["MONEYFLOW_AGE_RECIPIENT"] = policy["recipient"]
        config = ram / "work/supabase/config.toml"
        write_private(config, b'project_id = "moneyflow-backup"\n[db]\nmajor_version = 17\n')
        checksum = backup.create(SimpleNamespace(workdir=config.parents[1], remote_project=policy["source"].removeprefix("supabase:"),
                                 local_project=None, policy=ram / "policy.json", signing_key=path,
                                 output=ram / "objects/backup.age"))
        if not all((ram / "home" / marker).is_file() for marker in ("roles.helper", "schema.helper", "data.helper")):
            raise DrillError("Expected all three pinned dump helper invocations")
        write_private(ram / "checksum", checksum.encode("ascii"))
    finally:
        path.unlink(missing_ok=True)
        for dirname in ("work", "home"):
            shutil.rmtree(external(ram / dirname))


def upload(ram):
    policy = trusted(ram)
    checksum = (ram / "checksum").read_text(encoding="ascii")
    account = take("MF_R2_ACCOUNT")
    if not re.fullmatch("[0-9a-f]{32}", account) or not backup.HEX.fullmatch(checksum):
        raise DrillError("Invalid transfer configuration")
    writer = (take("MF_WRITER_ID"), take("MF_WRITER_SECRET"))
    reader = (take("MF_READER_ID"), take("MF_READER_SECRET"))
    if writer[0] == reader[0] or writer[1] == reader[1]:
        raise DrillError("Distinct R2 identities required")
    base = r2.location("completed", uuid.uuid4().hex)
    with ExitStack() as stack:
        w = stack.enter_context(closing(r2.client(account, writer)))
        r = stack.enter_context(closing(r2.client(account, reader)))
        r2.transfer(w, r, base, ram / "objects/backup.age", policy, checksum)
    print("Verified backup", base, checksum, flush=True)


def main(phase):
    # Retain only this phase's handoff. In particular the AWS SDK must never
    # discover a profile, endpoint override, proxy, or a runner control file.
    names = {"policy": ("MF_POLICY_B64",), "signer": ("MF_SIGNER_B64",),
             "export": ("SUPABASE_ACCESS_TOKEN", "SUPABASE_DB_PASSWORD"),
             "upload": ("MF_R2_ACCOUNT", "MF_WRITER_ID", "MF_WRITER_SECRET",
                        "MF_READER_ID", "MF_READER_SECRET")}[phase]
    root = external(Path(os.environ["MF_ROOT"]))
    ram = external(root / "ram")
    require_private(root)
    require_private(ram)
    if not os.path.ismount(ram):
        raise DrillError("Private job mount required")
    handoff = {k: take(k) for k in names}
    os.environ.clear()
    home = ram / ("upload-home" if phase == "upload" else "home")
    os.environ.update(HOME=str(home), TMPDIR=str(ram / "scratch"),
                      PATH=f"{root}/bin:/usr/bin:/bin", MONEYFLOW_AGE_BIN=str(root / "tools/age"),
                      MONEYFLOW_SUPABASE_BIN=str(root / "tools/supabase"))
    os.environ.update(handoff)
    os.chdir(ram)
    if phase == "policy":
        write_private(ram / "policy.json", base64.b64decode(take("MF_POLICY_B64"), validate=True))
        trusted(ram)
    else:
        {"signer": signer, "export": export, "upload": upload}[phase](ram)


if __name__ == "__main__":
    os.umask(0o077)
    logging.disable(logging.CRITICAL)
    try:
        main(sys.argv[1])
    except Exception:
        sys.exit("Protected backup step failed")
