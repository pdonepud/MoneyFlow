"""Regression coverage for resource limits, provenance, privacy and Git hygiene."""
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
import zipfile
from hashlib import sha256
from pathlib import Path
from unittest.mock import patch

import backup_archive as archive
import check_staged
import provenance
import resources


class ResourceTests(unittest.TestCase):
    def setUp(self):
        ctx = tempfile.TemporaryDirectory()
        self.addCleanup(ctx.cleanup)
        self.root = Path(ctx.name)
        self.stage = self.root / "stage"
        self.stage.mkdir()
        self.parts = {name: b"synthetic fixture" for name in archive.DUMPS}
        self.meta = dict(format=archive.FORMAT, cli=archive.CLI_VERSION, age=archive.AGE_VERSION,
                         catalog_sha256="a"*64, created_utc="2026-01-01T00:00:00Z",
                         files={k:{"bytes":len(v),"sha256":sha256(v).hexdigest()} for k,v in self.parts.items()})

    def bundle(self, raw=None):
        path = self.root / "fixture.zip"
        with zipfile.ZipFile(path, "w") as z:
            for name, data in self.parts.items():
                z.writestr(name, data)
            z.writestr("manifest.json", raw if raw is not None else json.dumps(self.meta))
        return path

    def test_ciphertext_member_aggregate_and_scratch_limits(self):
        for limit in ("CIPHERTEXT","MEMBER","AGGREGATE","SCRATCH"):
            with self.subTest(limit=limit), patch.dict(os.environ, {"MONEYFLOW_MAX_"+limit+"_BYTES":"4"}):
                with self.assertRaises(archive.DrillError):
                    archive.unpack(self.bundle(), self.stage)
                self.assertEqual(list(self.stage.iterdir()), [])

    def test_recovery_budget_boundaries(self):
        mib = 1 << 20
        for limits, maximum in (
            (resources.Limits(512*mib, 384*mib, 512*mib, 2048*mib), (2048*mib-mib)//4),
            (resources.Limits(100, 64, 100, mib+4*67+3), 67),
            (resources.Limits(40, 64, 100, 3*mib), 40),
        ):
            with self.subTest(maximum=maximum):
                self.assertEqual(limits.recovery_bytes(maximum), 4*maximum+mib)
                with self.assertRaises(archive.DrillError):
                    limits.recovery_bytes(maximum+1)

    def test_seal_checks_actual_size_before_publication(self):
        maximum = 128
        limits = resources.Limits(1024, 1024, 2048, (1 << 20) + 4*maximum)
        for size in (maximum, maximum+1):
            with self.subTest(size=size):
                stage = self.root/str(size)
                stage.mkdir()
                for name, data in self.parts.items():
                    (stage/name).write_bytes(data)
                output = self.root/f"{size}.age"

                def synthetic_encryption(args, dest, limit):
                    dest.write_bytes(b"x"*size)
                    return 0  # The budget must use the file, independently of the tool report.

                with patch.object(resources.Limits, "configured", return_value=limits), \
                     patch.object(archive, "bounded_command", side_effect=synthetic_encryption):
                    if size == maximum:
                        archive.seal(stage, output, "fixture", "fixture", "a"*64)
                        self.assertEqual(output.stat().st_size, maximum)
                    else:
                        with self.assertRaisesRegex(archive.DrillError, "recovery scratch budget"):
                            archive.seal(stage, output, "fixture", "fixture", "a"*64)
                        self.assertFalse(output.exists())

    def test_duplicate_nested_keys_and_wrong_types(self):
        raw = json.dumps(self.meta)
        for changed in (raw.replace('"bytes":', '"bytes":1,"bytes":', 1),
                        raw.replace('"bytes": 17','"bytes": true'),
                        raw.replace('"bytes": 17','"bytes": 17.0'),
                        raw.replace('"created_utc":', '"unknown": 0, "created_utc":')):
            self.assertNotEqual(raw, changed)
            with self.assertRaises(archive.DrillError):
                archive.unpack(self.bundle(changed), self.stage)
        self.assertEqual(list(self.stage.iterdir()), [])

    def test_zip64_locator_rejected_before_directory_allocation(self):
        path = self.bundle()
        with path.open("r+b") as stream:
            stream.seek(-42, 2)
            stream.write(b"PK\x06\x07")
        with self.assertRaisesRegex(archive.DrillError,"ZIP64"):
            archive.unpack(path, self.stage)

    @unittest.skipUnless(os.name == "nt", "Windows DACL")
    def test_readable_private_key_rejected(self):
        with archive.private_temp() as tmp:
            key = Path(tmp)/"fixture"
            key.write_bytes(b"synthetic")
            subprocess.run(["icacls",key,"/grant","*S-1-1-0:(R)"],check=True,stdout=subprocess.DEVNULL)
            with self.assertRaisesRegex(archive.DrillError, "ACL"):
                archive.private_key(key)

    def test_partial_extraction_cleanup(self):
        self.meta["files"]["data.sql"]["sha256"] = "0"*64
        with self.assertRaisesRegex(archive.DrillError,"Integrity"):
            archive.unpack(self.bundle(), self.stage)
        self.assertEqual(list(self.stage.iterdir()), [])

    def test_stream_writer_caps_actual_bytes(self):
        with self.assertRaises(archive.DrillError):
            resources.bounded_command([sys.executable,"-c","print('s'*1024)"],self.root/"partial",32)
        self.assertFalse((self.root/"partial").exists())

    def test_credentials_not_inherited_and_diagnostics_redacted(self):
        keys = ("SUPABASE_ACCESS_TOKEN","PGPASSWORD","AWS_SECRET_ACCESS_KEY","SSH_AUTH_SOCK",
                "AGE_IDENTITIES","SENTRY_AUTH_TOKEN","MONEYFLOW_SIGNING_KEY")
        sentinel = "synthetic-private-sentinel"
        with patch.dict(os.environ, dict.fromkeys(keys, sentinel)):
            args = [sys.executable, "-c", "import os; print(any(k in os.environ for k in "+repr(keys)+"))"]
            self.assertEqual(archive.run(args,capture=True), "False")
            output = self.root/"output"
            resources.bounded_command(args, output, 32)
            self.assertEqual(output.read_text().strip(),"False")
            with self.assertRaises(archive.DrillError) as failed:
                archive.run([sys.executable, "-c", "import sys; sys.exit("+repr(sentinel)+")"])
            self.assertNotIn(sentinel,str(failed.exception))

    def test_public_pin_is_validated_by_age(self):
        age = os.getenv("MONEYFLOW_TEST_AGE_BIN")
        if not age:
            self.skipTest("real age not configured")
        broken = archive.recipient_key("age1" + "q"*58)
        with self.assertRaises(archive.DrillError):
            archive.run([age, "-r", broken])

    def test_signed_export_window_and_consistency(self):
        policy = dict(source="local:fixture",recipient="test")
        record = dict(**policy,format=archive.FORMAT,ciphertext_sha256="b"*64,created_utc="2026-02-01T00:00:00Z",
                      export_started_utc="2026-02-01T00:00:00Z",export_finished_utc="2026-01-01T00:00:00Z",
                      consistency=provenance.CONSISTENCY)
        with self.assertRaisesRegex(archive.DrillError,"export window"):
            provenance.verify(dict(record=record,signature=""), "b"*64, policy, self.stage)

    def test_renamed_material_content_check(self):
        for raw in (b"age-encryption.org/v1\n",b"AGE-SECRET-KEY-1TEST\n", b"-- PostgreSQL database dump\n",
                    b"-----BEGIN OPENSSH PRIVATE KEY-----\n",b"PGDMP\0",self.bundle().read_bytes()):
            self.assertTrue(check_staged.sensitive(io.BytesIO(raw)))
        self.assertFalse(check_staged.sensitive(io.BytesIO(b"CREATE TABLE test(id int);\n")))

    def test_clean_checkout_scans_changed_commit_blobs(self):
        # Manufacture commits only in this throwaway fixture, without hooks or signing.
        repo = self.root/"git-fixture"
        repo.mkdir()
        env = resources.child_env({"GIT_CONFIG_NOSYSTEM":"1", "GIT_CONFIG_GLOBAL":os.devnull})
        def git(*args):
            return subprocess.check_output(["git", "-C", str(repo), "-c", "user.name=Fixture",
                "-c", "user.email=fixture@example.invalid", *args], env=env, stderr=subprocess.DEVNULL).decode().strip()

        git("init", "--quiet", "--template=")
        original = repo/"fixture.age"
        original.write_bytes(b"age-encryption.org/v1\nsynthetic header only\n")
        git("add", "--", original.name)
        base = git("commit-tree", git("write-tree"), "-m", "synthetic base")
        git("mv", "--", original.name, "renamed.txt")
        tree = git("write-tree")
        head = git("commit-tree", tree, "-p", base, "-m", "synthetic rename")
        git("checkout", "--quiet", "--detach", head)
        self.assertEqual(git("status", "--porcelain"), "")
        with patch.object(check_staged, "ROOT", repo):
            check_staged.check()
            check_staged.check(head, head)
            with self.assertRaisesRegex(ValueError, "backup material"):
                check_staged.check(base, head)
            unrelated = git("commit-tree", tree, "-m", "unrelated fixture")
            for left, right in ((base, None), (None, head), ("--cached", head),
                                ("0"*len(base), head), (tree, head), (unrelated, head)):
                with self.subTest(left=left, right=right), self.assertRaises((ValueError, subprocess.CalledProcessError)):
                    check_staged.check(left, right)

    @unittest.skipUnless(os.name=="nt","Windows junction")
    def test_junction_rejected(self):
        link = self.root/"alias"
        subprocess.run(["cmd","/d","/c","mklink","/J",str(link),str(self.stage)],check=True,stdout=subprocess.DEVNULL)
        try:
            with self.assertRaises(archive.DrillError):
                archive.external(link/"identity")
        finally:
            link.rmdir()

    @unittest.skipIf(os.name=="nt","POSIX ownership and FIFO")
    def test_key_mode_symlink_and_fifo(self):
        key = self.root/"key"
        key.touch(mode=0o600)
        self.assertEqual(archive.private_key(key),key)
        key.chmod(0o640)
        with self.assertRaises(archive.DrillError):
            archive.private_key(key)
        alias = self.root/"link"
        alias.symlink_to(key)
        with self.assertRaises(archive.DrillError):
            archive.external(alias)
        fifo = self.root/"pipe"
        os.mkfifo(fifo)
        with self.assertRaises(archive.DrillError):
            resources.regular(fifo)
