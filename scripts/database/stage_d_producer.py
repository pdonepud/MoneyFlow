"""Disposable integration of the Stage C phases with synthetic SQL and an in-memory bucket."""
from contextlib import ExitStack, chdir, redirect_stdout
import base64
import hashlib
import io
import logging
import os
from pathlib import Path
import shutil
import sys
from unittest.mock import Mock, patch

import backup_archive as archive
import production_backup as prod
import provenance
import r2_backup as r2


def require(ok, label):
    if not ok:
        raise RuntimeError(label)


class Bucket:
    def __init__(self):
        self.objects = {}
        self.events = []

    def put_object(self, *, Bucket, Key, Body, ContentLength, IfNoneMatch):
        data = Body.read()
        require(Bucket == r2.BUCKET and Key not in self.objects and IfNoneMatch == "*"
                and len(data) == ContentLength, "conditional publication")
        self.objects[Key] = data
        self.events.append(("put", Key))

    def get_object(self, *, Bucket, Key):
        require(Bucket == r2.BUCKET, "read bucket")
        self.events.append(("get", Key))
        data = self.objects[Key]
        return {"ContentLength": len(data), "Body": io.BytesIO(data)}

def exercise(root, run_id, attempt):
    ram = root / "ram"
    archive.require_private(ram)
    require(os.path.ismount(ram), "private mount")
    with archive.private_temp(ram) as temp, ExitStack() as stack:
        stage = Path(temp)
        key = stage / "signer"
        identity = stage / "identity"
        archive.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", key])
        keygen = root / "tools/age-keygen"
        archive.run([keygen, "-o", identity])
        recipient = archive.run([keygen, "-y", identity], capture=True)
        pub = " ".join(key.with_suffix(".pub").read_text().split()[:2])
        policy = provenance.canonical(dict(source="supabase:"+"a"*20, recipient=recipient, producer_key=pub)) + b"\n"
        fingerprint = archive.run(["ssh-keygen", "-E", "sha256", "-lf", key.with_suffix(".pub")], capture=True).split()[1]
        stack.enter_context(patch.object(prod, "POLICY_SHA", hashlib.sha256(policy).hexdigest()))
        stack.enter_context(patch.object(prod, "SIGNER_FP", fingerprint))
        fixture = stage / "fixture-cli"
        shutil.copyfile(Path(__file__).with_name("stage_d_fixture.sh"), fixture)
        fixture.chmod(0o700)
        checked = prod.backup.checked_tool

        def select_tool(name, version, override):
            installed = checked(name, version, override)
            return str(fixture) if name == "supabase" else installed

        stack.enter_context(patch.object(prod.backup, "checked_tool", side_effect=select_tool))
        # The fixture CLI has no DB connection code. The R2 factory is replaced
        # before the very first phase; an unexpected Python socket is fatal.
        stack.enter_context(patch("socket.socket.connect", side_effect=AssertionError("unexpected socket")))
        canary = f"mfstageD-{run_id}-{attempt}-"
        bucket = Bucket()
        writer = Mock(spec=["put_object", "close"])
        reader = Mock(spec=["get_object", "close"])
        writer.put_object.side_effect = bucket.put_object
        reader.get_object.side_effect = bucket.get_object
        def client(account, pair):
            require(account == "0"*32 and pair in ((canary+"writer", canary+"writekey"),
                    (canary+"reader", canary+"readkey")), "mock credentials")
            return writer if pair[0] == canary+"writer" else reader
        stack.enter_context(patch.object(r2, "client", side_effect=client))
        output = io.StringIO()
        def phase(name, **env):
            with patch.dict(os.environ, {"MF_ROOT": str(root), **env}, clear=True), chdir(ram), redirect_stdout(output):
                prod.main(name)

        phase("policy", MF_POLICY_B64=base64.b64encode(policy).decode())
        raw = key.read_bytes()
        key.unlink()
        phase("signer", MF_SIGNER_B64=base64.b64encode(raw).decode())
        require((ram / "producer").stat().st_mode & 0o777 == 0o600, "key mode")
        phase("export", SUPABASE_ACCESS_TOKEN=canary+"token", SUPABASE_DB_PASSWORD=canary+"db")
        require(all(not (ram / n).exists() for n in ("producer", "work", "home")), "export cleanup")
        phase("upload", MF_R2_ACCOUNT="0"*32, MF_WRITER_ID=canary+"writer", MF_WRITER_SECRET=canary+"writekey",
              MF_READER_ID=canary+"reader", MF_READER_SECRET=canary+"readkey")
        cipher = ram / "objects/backup.age"
        key_name = bucket.events[0][1]
        require(bucket.events == [("put", key_name), ("get", key_name), ("put", key_name+".manifest.json")]
                and bucket.objects[key_name] == cipher.read_bytes(), "verified readback order")
        expected = "Verified backup " + key_name.rsplit("/", 1)[0] + " " + archive.digest(cipher)
        require(output.getvalue().splitlines() == [expected], "unexpected producer output")
        archive.run([root / "tools/age", "-d", "-i", identity, "-o", stage / "plain.zip", cipher])
        archive.unpack(stage / "plain.zip", stage)
        require(all((stage / name).read_bytes() == b"SELECT 42;\n" for name in archive.DUMPS), "synthetic SQL")
    require(not list((ram / "scratch").iterdir()), "plaintext scratch not empty")


if __name__ == "__main__":
    os.umask(0o077)
    logging.disable(logging.CRITICAL)
    try:
        exercise(Path(os.environ["MF_ROOT"]), os.environ["GITHUB_RUN_ID"], os.environ["GITHUB_RUN_ATTEMPT"])
    except Exception:
        sys.exit("Synthetic producer acceptance failed")
    print("Synthetic producer, Docker helper, signature, encryption and readback passed")
