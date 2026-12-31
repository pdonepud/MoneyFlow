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

# Isolated mode excludes the script directory. Add only the reviewed checkout
# directory for sibling modules, never the working directory or PYTHONPATH.
if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parent))

import backup
import provenance
import r2_backup as r2
from backup_archive import external, private_key, run
from resources import DrillError, Limits, copy_limited, json_object, open_regular, require_private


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
    with open_regular(external(ram / "policy.json")) as stream:
        raw = stream.read(16385)
    if len(raw) > 16384 or hashlib.sha256(raw).hexdigest() != POLICY_SHA:
        raise DrillError("Unapproved policy bytes")
    policy = provenance.validate_policy(json_object(raw))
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


def publish_draft(encrypted, output, checksum, policy, started, finished):
    record = provenance.make_record(checksum, policy, started, finished)
    os.link(encrypted, output)
    output.chmod(0o444)
    path = output.with_name("draft.json")
    encoded = provenance.canonical(record)
    write_private(path, encoded)
    path.chmod(0o444)
    return hashlib.sha256(encoded).hexdigest()


def export(ram):
    try:
        policy = trusted(ram)
        for name in ("SUPABASE_ACCESS_TOKEN", "SUPABASE_DB_PASSWORD"):
            if not os.environ.get(name):
                raise DrillError("Missing database credential")
        os.environ["MONEYFLOW_AGE_RECIPIENT"] = policy["recipient"]
        config = ram / "work/supabase/config.toml"
        write_private(config, b'project_id = "moneyflow-backup"\n[db]\nmajor_version = 17\n')
        commitment = None
        def save_ciphertext(*args):
            nonlocal commitment
            commitment = publish_draft(*args)

        backup.export_ciphertext(SimpleNamespace(workdir=config.parents[1],
            remote_project=policy["source"].removeprefix("supabase:"), local_project=None,
            policy=ram / "policy.json", output=ram.parent / "outbox/backup.age"), save_ciphertext)
        if not all((ram / "home" / marker).is_file() for marker in ("roles.helper", "schema.helper", "data.helper")):
            raise DrillError("Expected all three pinned dump helper invocations")
        return commitment
    finally:
        for dirname in ("work", "home"):
            shutil.rmtree(external(ram / dirname))


def sign(ram):
    # The launcher freezes the export superblock and proves the exporting
    # processes are gone before mounting these inputs in the signer namespace.
    key = ram / "producer"
    try:
        policy = trusted(ram)
        verify_key(key, policy)
        source = ram.parent / "outbox"
        with open_regular(source / "backup.age") as stream:
            length = os.fstat(stream.fileno()).st_size
            Limits.configured().recovery_bytes(length)
            if not stream.read(22).startswith(b"age-encryption.org/v1\n"):
                raise DrillError("Expected age ciphertext")
            stream.seek(0)
            checksum = hashlib.file_digest(stream, "sha256").hexdigest()
        record = provenance.read_json(source / "draft.json")
        commitment = take("MF_EXPORT_COMMITMENT")
        if hashlib.sha256(provenance.canonical(record)).hexdigest() != commitment:
            raise DrillError("Export receipt mismatch")
        if record.get("format") != provenance.FORMAT:
            raise DrillError("Unexpected manifest version")
        with backup.private_temp(ram) as tmp:
            envelope = provenance.sign_record(record, checksum, policy, key, Path(tmp))
        signed = ram.parent / "attestation/manifest.json"
        write_private(signed, provenance.canonical(envelope))
        signed.chmod(0o444)
        return checksum
    finally:
        key.unlink(missing_ok=True)


def upload(ram):
    policy = trusted(ram)
    signed = ram.parent / "attestation/manifest.json"
    envelope = provenance.read_json(signed)
    checksum = envelope["record"]["ciphertext_sha256"]
    account = take("MF_R2_ACCOUNT")
    if not re.fullmatch("[0-9a-f]{32}", account) or not backup.HEX.fullmatch(checksum):
        raise DrillError("Invalid transfer configuration")
    writer = (take("MF_WRITER_ID"), take("MF_WRITER_SECRET"))
    reader = (take("MF_READER_ID"), take("MF_READER_SECRET"))
    if writer[0] == reader[0] or writer[1] == reader[1]:
        raise DrillError("Distinct R2 identities required")
    base = r2.location("completed", uuid.uuid4().hex)
    with ExitStack() as stack:
        archive = Path(stack.enter_context(backup.private_temp(ram))) / "backup.age"
        with open_regular(ram.parent / "outbox/backup.age") as stream, archive.open("xb") as output:
            length = os.fstat(stream.fileno()).st_size
            Limits.configured().recovery_bytes(length)
            if copy_limited(stream, output, length) != length:
                raise DrillError("Incomplete ciphertext")
        write_private(provenance.sidecar(archive), provenance.canonical(envelope))
        w = stack.enter_context(closing(r2.client(account, writer)))
        r = stack.enter_context(closing(r2.client(account, reader)))
        r2.transfer(w, r, base, archive, policy, checksum)
    return f"{base} {checksum}"


def main(phase):
    # Retain only this phase's handoff. In particular the AWS SDK must never
    # discover a profile, endpoint override, proxy, or a runner control file.
    names = {"policy": ("MF_POLICY_B64",), "signer": ("MF_SIGNER_B64", "MF_POLICY_B64"), "sign": ("MF_EXPORT_COMMITMENT",),
             "export": ("SUPABASE_ACCESS_TOKEN", "SUPABASE_DB_PASSWORD"),
             "upload": ("MF_R2_ACCOUNT", "MF_WRITER_ID", "MF_WRITER_SECRET",
                        "MF_READER_ID", "MF_READER_SECRET")}[phase]
    root = external(Path(os.environ["MF_ROOT"]))
    ram = external(root / "ram")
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
    if phase == "signer":
        for directory in ("home", "scratch"):
            (ram / directory).mkdir(mode=0o700)
    if phase in ("policy", "signer"):
        write_private(ram / "policy.json", base64.b64decode(take("MF_POLICY_B64"), validate=True))
        trusted(ram)
    if phase != "policy":
        return {"signer": signer, "sign": sign, "export": export, "upload": upload}[phase](ram)


if __name__ == "__main__":
    os.umask(0o077)
    logging.disable(logging.CRITICAL)
    try:
        main(sys.argv[1])
    except Exception:
        sys.exit("Protected backup step failed")
