"""Offline regression tests. Set MONEYFLOW_TEST_AGE_BIN to also exercise real age."""
import json
import os
import tempfile
import unittest
import zipfile
from argparse import Namespace
from hashlib import sha256
from pathlib import Path
from unittest.mock import patch

import backup
import backup_archive as archive
import recover
import recovery_target as target


class ArchiveTests(unittest.TestCase):
    def setUp(self):
        tmp = archive.private_temp()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.stage = self.root / "scratch"
        self.stage.mkdir()
        self.parts = {name: b"-- synthetic fixture\n" for name in archive.DUMPS}
        self.manifest = dict(format=archive.FORMAT, cli=archive.CLI_VERSION, age=archive.AGE_VERSION,
                             catalog_sha256="a" * 64,
                             created_utc="2026-11-25T00:00:00+00:00", files={k: dict(bytes=len(v), sha256=sha256(v).hexdigest())
                                    for k, v in self.parts.items()})

    def bundle(self):
        path = self.root / "test.zip"
        with zipfile.ZipFile(path, "w") as bundle:
            for k, v in self.parts.items():
                bundle.writestr(k, v)
            bundle.writestr("manifest.json", json.dumps(self.manifest))
        return path

    def test_dump_network(self):
        with patch.object(backup.os, "name", "posix"), patch.object(backup.recovery_target, "docker") as engine:
            self.assertEqual(backup.dump_network(None), [])
            engine.assert_not_called()
            engine.return_value = "Docker Desktop"
            self.assertEqual(backup.dump_network("source"), ["--network-id", "bridge"])
            engine.assert_called_once_with("info", "--format", "{{.OperatingSystem}}", capture=True)
            engine.return_value = "Ubuntu 24.04"
            self.assertEqual(backup.dump_network("source"), [])
        with patch.object(backup.os, "name", "nt"), patch.object(backup.recovery_target, "docker") as engine:
            self.assertEqual(backup.dump_network("source"), ["--network-id", "bridge"])
            engine.assert_not_called()

    def test_valid_members(self):
        self.assertEqual(archive.unpack(self.bundle(), self.stage), "a" * 64)
        self.assertEqual((self.stage / "data.sql").read_bytes(), self.parts["data.sql"])

    def test_bad_member_checksum(self):
        self.parts["data.sql"] = b"x" * len(self.parts["data.sql"])
        with self.assertRaisesRegex(archive.DrillError, "Integrity"):
            archive.unpack(self.bundle(), self.stage)

    def test_incomplete_exports(self):
        del self.parts["roles.sql"]
        with self.assertRaises(archive.DrillError):
            archive.unpack(self.bundle(), self.stage)

    def test_missing_manifest_entry(self):
        del self.manifest["files"]["roles.sql"]
        with self.assertRaises(archive.DrillError):
            archive.unpack(self.bundle(), self.stage)

    def test_archive_traversal(self):
        self.parts["../outside.sql"] = b"bad"
        with self.assertRaises(archive.DrillError):
            archive.unpack(self.bundle(), self.stage)
        self.assertFalse(list(self.stage.iterdir()))

    def test_unsafe_paths(self):
        for p in (Path("relative.age"), self.root / ".." / "input.age",
                  archive.ROOT / "data.sql", self.root / "OneDrive" / "key.txt"):
            with self.subTest(p=p), self.assertRaises(archive.DrillError):
                archive.external(p)

    def test_missing_recipient_precedes_exports(self):
        with patch.dict(os.environ, {"MONEYFLOW_AGE_RECIPIENT": ""}), patch.object(backup, "run") as run:
            with self.assertRaisesRegex(archive.DrillError, "recipient"):
                backup.create(Namespace())
            run.assert_not_called()

    def test_failed_export_cleans_plaintext_and_publishes_nothing(self):
        workdir = self.root / "supabase"
        workdir.mkdir()
        (workdir / "config.toml").write_text('project_id="source"')

        args = Namespace(policy="fixture", local_project="source", remote_project=None, workdir=self.root,
                         output=self.root / "test.age")
        created = []

        def fingerprint(cli, target, workdir, env):
            helper = Path(env["TMPDIR"])
            self.assertEqual({env[k] for k in ("TMP", "TEMP", "TMPDIR")}, {str(helper)})
            archive.require_private(helper)
            (helper / "runtime.node").write_bytes(b"x" * 16)
            return "a"*64

        def fail(args, dest, limit, **kwargs):
            dest = Path(dest)
            self.assertEqual(Path(kwargs["env"]["TMPDIR"]).parent, dest.parent)
            self.assertEqual(limit, 128 - 16 - sum(p.stat().st_size for p in created))
            dest.write_text("-- partial export")
            created.append(dest)
            if dest.name == "schema.sql":
                raise archive.DrillError("synthetic export failure")
            return dest.stat().st_size

        with patch.dict(os.environ, {"MONEYFLOW_AGE_RECIPIENT": "age1" + "q"*58,
                                     "MONEYFLOW_MAX_SCRATCH_BYTES": "128"}), \
                patch.object(backup, "local_source", return_value="a"*64), \
                patch.object(backup, "dump_network", return_value=[]), \
                patch.object(backup.provenance, "policy_at", return_value={"source":"local:source", "recipient":"age1"+"q"*58}), \
                patch.object(backup, "checked_tool", return_value="fixture"), \
                patch.object(backup, "fingerprint", side_effect=fingerprint), \
                patch.object(backup, "run", return_value=json.dumps({"rows":[{"contract_ok":True}]})), \
                patch.object(backup, "bounded_command", side_effect=fail):
            with self.assertRaisesRegex(archive.DrillError, "export failure"):
                backup.create(args)
        self.assertEqual(len(created), 2)
        self.assertFalse(created[0].parent.exists())
        self.assertFalse(args.output.exists())
        self.assertFalse(backup.provenance.sidecar(args.output).exists())

    def test_corrupt_ciphertext_never_decrypts_or_runs_sql(self):
        blob = self.root / "bad.age"
        blob.write_bytes(b"corrupt")
        args = Namespace(receipt=blob, project="test", approve_disposable="", backup=blob, identity=blob, sha256="a"*64)
        with patch.object(recover.provenance, "read_json"), patch.object(recover, "verify_target"), patch.object(recover, "checked_tool"), \
                patch.object(recover, "bounded_command") as decrypt, patch.object(recover, "docker") as docker:
            with self.assertRaisesRegex(archive.DrillError, "checksum"):
                recover.recover(args)
            decrypt.assert_not_called()
            docker.assert_not_called()

    @unittest.skipUnless(os.environ.get("MONEYFLOW_TEST_AGE_BIN"), "real age integration not selected")
    def test_real_age_roundtrip_and_no_overwrite(self):
        age = Path(os.environ["MONEYFLOW_TEST_AGE_BIN"])
        keygen = age.with_name("age-keygen" + age.suffix)
        key = self.root / "identity.txt"
        archive.run([keygen, "-o", key])
        recipient = archive.recipient_key(archive.run([keygen, "-y", key], capture=True))
        for k, v in self.parts.items():
            (self.stage / k).write_bytes(v)
        output = self.root / "out.age"
        checksum = archive.seal(self.stage, output, recipient, age, "a"*64)
        self.assertEqual(archive.digest(output), checksum)
        plain = self.root / "verified.zip"
        archive.run([age, "-d", "-i", key, "-o", plain, output])
        target = self.root / "unpacked"
        target.mkdir()
        self.assertEqual(archive.unpack(plain, target), "a"*64)
        (self.stage / "plaintext.zip").unlink()
        with self.assertRaises(FileExistsError):
            archive.seal(self.stage, output, recipient, age, "a"*64)
        self.assertEqual(archive.digest(output), checksum)


class TargetTests(unittest.TestCase):
    def test_invalid_target_and_missing_approval(self):
        for name, approval in [("db.prod.supabase.co","f"*64), ("postgres://localhost","f"*64),
                               ("moneyflow-recovery-000000000000","yes")]:
            with self.subTest(name=name), patch.object(target, "inspect") as inspect:
                with self.assertRaises(archive.DrillError):
                    target.verify_target(name, approval, {})
                inspect.assert_not_called()

    def test_wrong_container_id(self):
        project = "moneyflow-recovery-000000000000"
        receipt = dict(project=project, container="a"*64, nonce="c"*64)
        info = ["b"*64, {}, "", "postgres", True, {}, {}, {}, []]
        with patch.object(target, "inspect", return_value=info), self.assertRaises(archive.DrillError):
            target.verify_target(project, "a"*64, receipt)

    def test_port_and_network_restrictions(self):
        for host in ("", "::", "0.0.0.0", "192.0.2.4", "127.0.0.1"):
            with self.subTest(host=host), self.assertRaises(archive.DrillError):
                target.check_isolation({"NetworkMode":"bridge"}, {"bridge":{}}, {"5432/tcp":[{"HostIp":host}]}, [], "db")
