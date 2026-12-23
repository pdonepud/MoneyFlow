"""Offline production-path regressions. No GitHub, database or R2 credentials."""
import base64
from contextlib import ExitStack
import hashlib
import io
import importlib.util
import os
from pathlib import Path
import runpy
import sys
import unittest
from unittest.mock import Mock, patch

import backup_archive as archive
import production_backup as prod
import production_docker as helper
import provenance


class ProtectedBackupTests(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.ram = Path(self.stack.enter_context(archive.private_temp()))
        for name in ("objects", "work/supabase", "scratch", "home"):
            (self.ram / name).mkdir(mode=0o700, parents=True)
        self.key = self.ram / "fixture"
        archive.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", self.key])
        pub = " ".join((self.ram / "fixture.pub").read_text().split()[:2])
        self.policy = dict(source="supabase:" + "a"*20, recipient="age1"+"q"*58, producer_key=pub)
        fp = archive.run(["ssh-keygen", "-E", "sha256", "-lf", self.ram / "fixture.pub"], capture=True).split()[1]
        self.stack.enter_context(patch.object(prod, "SIGNER_FP", fp))
        self.anchor()
        self.stack.enter_context(patch.dict(os.environ, MF_SIGNER_B64=base64.b64encode(self.key.read_bytes()).decode(),
                                           SUPABASE_ACCESS_TOKEN="synthetic", SUPABASE_DB_PASSWORD="fixture-only"))

    def anchor(self):
        data = provenance.canonical(self.policy) + b"\n"
        (self.ram / "policy.json").write_bytes(data)
        self.stack.enter_context(patch.object(prod, "POLICY_SHA", hashlib.sha256(data).hexdigest()))

    def test_policy_substitution_and_wrong_key_precede_database(self):
        path = self.ram / "policy.json"
        path.write_bytes(path.read_bytes() + b" ")
        with patch.object(prod.backup, "create") as db:
            with self.assertRaisesRegex(archive.DrillError, "policy bytes"):
                prod.signer(self.ram)
            self.anchor()
            with patch.object(prod, "SIGNER_FP", "different"), self.assertRaises(archive.DrillError):
                prod.signer(self.ram)
            other = self.ram / "other"
            archive.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", other])
            os.environ["MF_SIGNER_B64"] = base64.b64encode(other.read_bytes()).decode()
            with self.assertRaisesRegex(archive.DrillError, "identity mismatch"):
                prod.signer(self.ram)
            db.assert_not_called()
        self.assertFalse((self.ram / "producer").exists())

    def test_failed_export_removes_signer_and_has_no_receipt(self):
        prod.signer(self.ram)
        if os.name == "posix":
            self.assertEqual((self.ram / "producer").stat().st_mode & 0o777, 0o600)
        self.assertNotIn("MF_SIGNER_B64", os.environ)
        with patch.object(prod.backup, "create", side_effect=archive.DrillError), self.assertRaises(archive.DrillError):
            prod.export(self.ram)
        self.assertFalse((self.ram / "producer").exists())
        self.assertFalse((self.ram / "checksum").exists())
        self.assertFalse((self.ram / "home").exists())
        self.assertFalse((self.ram / "work").exists())
        self.assertEqual(list((self.ram / "objects").iterdir()), [])

    def test_duplicate_r2_credentials_refused_before_client(self):
        (self.ram / "checksum").write_text("b"*64)
        with patch.dict(os.environ, MF_R2_ACCOUNT="a"*32, MF_WRITER_ID="same", MF_READER_ID="same",
                        MF_WRITER_SECRET="one", MF_READER_SECRET="two"), patch.object(prod.r2, "client") as client:
            with self.assertRaisesRegex(archive.DrillError, "Distinct"):
                prod.upload(self.ram)
            client.assert_not_called()

    @unittest.skipUnless(os.name == "posix" and os.environ.get("MONEYFLOW_TEST_AGE_BIN"),
                         "select a verified Linux age binary for the synthetic export")
    def test_signed_encrypted_export_and_verified_publication(self):
        age = Path(os.environ["MONEYFLOW_TEST_AGE_BIN"])
        identity = self.ram / "age-key"
        archive.run([age.with_name("age-keygen"), "-o", identity])
        self.policy["recipient"] = archive.run([age.with_name("age-keygen"), "-y", identity], capture=True)
        self.anchor()
        cli = self.ram / "synthetic-cli"
        cli.write_text("""#!/bin/sh
case "$*" in
  --version) echo 3.4.0 ;;
  *verify_permissions.sql*) echo '[{"contract_ok":true}]' ;;
  *catalog.sql*) echo '[{"catalog_sha256":"%s"}]' ;;
  *"db dump"*)
    case "$*" in
      *--role-only*) mode=roles ;;
      *--data-only*) mode=data ;;
      *) mode=schema ;;
    esac
    touch "$HOME/$mode.helper" || exit 1
    echo 'SELECT 42;' ;;
  *) exit 1 ;;
esac
""" % ("c"*64))
        cli.chmod(0o700)
        prod.signer(self.ram)
        with patch.dict(os.environ, HOME=str(self.ram / "home"), MONEYFLOW_AGE_BIN=str(age), MONEYFLOW_SUPABASE_BIN=str(cli)):
            prod.export(self.ram)
        self.assertFalse((self.ram / "producer").exists())
        cipher = self.ram / "objects/backup.age"
        plain = self.ram / "synthetic.zip"
        archive.run([age, "-d", "-i", identity, "-o", plain, cipher])
        extracted = self.ram / "extracted"
        extracted.mkdir()
        self.assertEqual(archive.unpack(plain, extracted), "c"*64)
        self.assertTrue(all((extracted / f).read_bytes() == b"SELECT 42;\n" for f in archive.DUMPS))
        events, objects = [], {}
        writer, reader = Mock(), Mock()
        def put(**kw):
            events.append(("put", kw["Key"]))
            objects[kw["Key"]] = kw["Body"].read()
        def get(**kw):
            events.append(("get", kw["Key"]))
            body = objects[kw["Key"]]
            return dict(Body=io.BytesIO(body), ContentLength=len(body))
        writer.put_object.side_effect = put
        reader.get_object.side_effect = get
        credentials = dict(MF_R2_ACCOUNT="a"*32, MF_WRITER_ID="w", MF_READER_ID="r",
                           MF_WRITER_SECRET="one", MF_READER_SECRET="two")
        with patch.dict(os.environ, credentials), patch.object(
                            prod.r2, "client", side_effect=[writer, reader]) as clients, patch("builtins.print"):
            prod.upload(self.ram)
        self.assertEqual([call.args[1] for call in clients.call_args_list], [("w","one"),("r","two")])
        self.assertEqual(events, [("put", events[0][1]), ("get", events[0][1]), ("put", events[0][1]+".manifest.json")])
        self.assertRegex(events[0][1], r"^completed/[0-9a-f]{32}/backup\.age$")
        self.assertEqual(objects[events[0][1]], cipher.read_bytes())
        for failure in ("put", "readback"):
            objects.clear()
            writer.put_object.side_effect = OSError("fixture") if failure == "put" else put
            reader.get_object.side_effect = lambda **kw: dict(ContentLength=1, Body=io.BytesIO(b"x"))
            with patch.dict(os.environ, credentials), patch.object(prod.r2, "client", side_effect=[writer, reader]), \
                    patch("builtins.print") as report, self.assertRaises((OSError, archive.DrillError)):
                prod.upload(self.ram)
            self.assertFalse(any(k.endswith(".manifest.json") for k in objects))
            report.assert_not_called()


class HelperTests(unittest.TestCase):
    def test_dump_password_uses_only_docker_stdin(self):
        with archive.private_temp() as tmp:
            argv = [helper.__file__, "run", "--rm", "-e", "PGPASSWORD", "-e", "RESERVED_ROLES",
                    helper.TAG, "bash", "-c", "true", "--"]
            with patch.object(sys, "argv", argv), patch.dict(os.environ, HOME=tmp, PGPASSWORD="fixture",
                     RESERVED_ROLES="fixture_role", SUPABASE_DB_PASSWORD="fixture"), patch(
                         "subprocess.run", return_value=Mock(returncode=0)) as docker, self.assertRaises(SystemExit) as end:
                runpy.run_path(helper.__file__, run_name="__main__")
            self.assertEqual(end.exception.code, 0)
            args, kwargs = docker.call_args
            self.assertNotIn("fixture", args[0])
            self.assertNotIn("fixture", kwargs["env"].values())
            self.assertEqual(kwargs["input"], b"fixture\n")
            self.assertTrue((Path(tmp) / "roles.helper").is_file())

    @unittest.skipUnless(importlib.util.find_spec("boto3"), "requires locked SDK wheels")
    def test_locked_sdk_accepts_conditional_create_without_network(self):
        from botocore.stub import Stubber
        with patch("socket.socket.connect", side_effect=AssertionError("Unexpected network access")):
            s3 = prod.r2.client("0"*32, ("disposable-id", "disposable-secret"))
            self.addCleanup(s3.close)
            stream = io.BytesIO(b"demo")
            params = dict(Bucket="moneyflow-backups", Key="synthetic/unit", Body=stream,
                          ContentLength=4, IfNoneMatch="*")
            with Stubber(s3) as stub:
                stub.add_response("put_object", {}, params)
                prod.r2.put(s3, "synthetic/unit", stream, 4)
                stub.assert_no_pending_responses()

    def test_digest_only_and_minimal_env(self):
        env = dict(HOME="/private", PGPASSWORD="synthetic", SUPABASE_ACCESS_TOKEN="unrelated")
        args = ["run","--rm","--network","host","--add-host","host.docker.internal:host-gateway",
                "-e","PGPASSWORD",helper.TAG,"bash","-c","true","--"]
        argv, child = helper.invocation(args, "fixture", env)
        self.assertIn(helper.DIGEST, argv)
        self.assertIn("--pull=never", argv)
        self.assertIn("--log-driver=none", argv)
        self.assertNotIn("synthetic", argv)
        self.assertNotIn("PGPASSWORD", child)
        self.assertNotIn("SUPABASE_ACCESS_TOKEN", child)
        self.assertEqual(child["PGSSLMODE"], "verify-full")
        for bad in (["pull", helper.TAG], ["run","--rm","another:tag","true"],
                    [*args[:2], "-e","SUPABASE_ACCESS_TOKEN",*args[2:]]):
            with self.assertRaises(ValueError):
                helper.invocation(bad, "fixture", env)
