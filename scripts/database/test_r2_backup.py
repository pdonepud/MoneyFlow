"""Offline R2 transport tests with real SSH signatures and separate S3 clients."""
import io
import json
import os
from pathlib import Path
import unittest
from unittest.mock import patch, Mock

import backup_archive as archive
import provenance
import r2_backup as r2
from resources import child_env


class TransferTests(unittest.TestCase):
    def setUp(self):
        tmp = archive.private_temp()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.input = root / "input.age"
        raw = root / "opaque"
        raw.write_bytes(b"synthetic encrypted payload stand-in")
        self.sha = archive.digest(raw)
        key = root / "key"
        archive.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", key])
        self.policy = dict(source="local:fixture", recipient="age1" + "q"*58,
                           producer_key=" ".join((root / "key.pub").read_text().split()[:2]))
        stamp = "2020-01-01T00:00:00+00:00"
        provenance.publish(raw, self.input, self.sha, self.policy, key, stamp, stamp)
        dest = root / "destination"
        dest.mkdir()
        self.output = dest / "result.age"
        self.base = r2.location("synthetic", "a"*32)
        self.objects = {}
        self.writer = Mock(spec=["put_object"])
        self.reader = Mock(spec=["get_object"])
        self.writer.put_object.side_effect = self.put
        self.reader.get_object.side_effect = self.get

    def put(self, Bucket, Key, Body, ContentLength, IfNoneMatch):
        self.assertEqual(Bucket, "moneyflow-backups")
        self.assertEqual(IfNoneMatch, "*")
        self.assertNotIn(Key, self.objects)
        data = Body.read()
        self.assertEqual(len(data), ContentLength)
        self.objects[Key] = data

    def get(self, Bucket, Key):
        self.assertEqual(Bucket, "moneyflow-backups")
        data = self.objects[Key]
        return dict(ContentLength=len(data), Body=io.BytesIO(data))

    def upload(self):
        r2.transfer(self.writer, self.reader, self.base, self.input, self.policy, self.sha)

    def download(self):
        r2.transfer(None, self.reader, self.base, self.output, self.policy, self.sha)

    def test_round_trip(self):
        self.upload()
        self.download()
        self.assertEqual(self.output.read_bytes(), self.input.read_bytes())
        self.assertEqual(provenance.sidecar(self.output).read_bytes(), provenance.sidecar(self.input).read_bytes())

    def test_failed_readback_leaves_only_incomplete_ciphertext(self):
        self.reader.get_object.side_effect = IOError
        with self.assertRaises(IOError):
            self.upload()
        self.assertEqual(list(self.objects), [self.base + r2.ARCHIVE])
        self.reader.get_object.side_effect = self.get
        with self.assertRaises(KeyError):
            self.download()
        self.assertEqual(list(self.output.parent.iterdir()), [])

    def test_invalid_downloads_leave_no_files(self):
        self.upload()
        valid = self.objects.copy()
        record = json.loads(valid[self.base + r2.RECORD])
        record["signature"] = "AAAA"
        for suffix, data in [(r2.RECORD, json.dumps(record).encode()), (r2.ARCHIVE, b"substitution")]:
            self.objects = valid.copy()
            self.objects[self.base + suffix] = data
            with self.assertRaises(archive.DrillError):
                self.download()
            self.assertEqual(list(self.output.parent.iterdir()), [])
        self.reader.get_object.side_effect = lambda **kw: dict(ContentLength=99, Body=io.BytesIO(b"x"))
        with self.assertRaisesRegex(archive.DrillError, "Truncated"):
            self.download()
        self.assertEqual(list(self.output.parent.iterdir()), [])

    def test_wrong_prefix(self):
        for prefix in ["other", "synthetic/../completed", "another-bucket/synthetic"]:
            with self.assertRaises(archive.DrillError):
                r2.location(prefix, "a"*32)

    def test_credentials_stay_out_of_environment(self):
        with patch.object(r2.sys.stdin, "isatty", return_value=True), patch.object(
                r2, "getpass", side_effect=["mock-writer-id", "mock-writer-secret"]):
            pair = r2.credentials("Writer")
        self.assertTrue(set(pair).isdisjoint(os.environ.values()))
        self.assertTrue(set(pair).isdisjoint(child_env(tool="ssh-keygen").values()))
        with patch.object(r2.sys.stdin, "isatty", return_value=False), self.assertRaises(archive.DrillError):
            r2.credentials("Writer")

    def test_upload_rejects_local_substitution_before_put(self):
        self.input.write_bytes(b"wrong local file")
        with self.assertRaisesRegex(archive.DrillError, "Local ciphertext"):
            self.upload()
        self.writer.put_object.assert_not_called()

    def test_upload_rejects_corrupt_readback_before_record(self):
        self.reader.get_object.side_effect = lambda **kw: dict(ContentLength=3, Body=io.BytesIO(b"bad"))
        with self.assertRaisesRegex(archive.DrillError, "Downloaded ciphertext"):
            self.upload()
        self.assertEqual(list(self.objects), [self.base + r2.ARCHIVE])


class RoleTests(unittest.TestCase):
    def test_upload_requires_distinct_read_key(self):
        args = ["r2_backup.py", "upload", "--account", "a"*32, "--prefix", "synthetic",
                "--archive", "fixture.age", "--policy", "trust", "--sha256", "b"*64]
        with patch.object(r2.sys, "argv", args), patch.object(r2, "external", side_effect=Path), \
                patch.object(provenance, "policy_at"), patch.object(r2, "client"), \
                patch.object(r2, "credentials", return_value=("same", "secret")), \
                patch.object(r2, "transfer") as transfer, patch.object(r2.logging, "disable"):
            with self.assertRaisesRegex(archive.DrillError, "distinct"):
                r2.main()
            transfer.assert_not_called()
