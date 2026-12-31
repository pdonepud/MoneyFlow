"""Offline production-path regressions. No GitHub, database or R2 credentials."""
import base64
from contextlib import ExitStack
import hashlib
import io
import importlib.util
import json
import os
from pathlib import Path
import unittest
from unittest.mock import Mock, patch

import backup_archive as archive
import production_backup as prod
import production_docker as helper
import production_broker as broker
import provenance
from resources import protect_scratch


class ProtectedBackupTests(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        root = Path(self.stack.enter_context(archive.private_temp()))
        self.ram, self.vault = root / "ram", root / "vault"
        for folder in (self.ram, self.vault, root / "outbox", root / "attestation"):
            folder.mkdir(mode=0o700)
        for folder in (self.ram, self.vault):
            protect_scratch(folder)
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
        (self.vault / "policy.json").write_bytes(data)
        self.stack.enter_context(patch.object(prod, "POLICY_SHA", hashlib.sha256(data).hexdigest()))

    def test_policy_substitution_and_wrong_key_precede_database(self):
        path = self.ram / "policy.json"
        path.write_bytes(path.read_bytes() + b" ")
        with patch.object(prod.backup, "export_ciphertext") as db:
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

    def test_failed_export_creates_no_signature_or_receipt(self):
        prod.signer(self.vault)
        self.assertFalse((self.ram / "producer").exists())
        with patch.object(prod.backup, "export_ciphertext", side_effect=archive.DrillError), \
                patch.object(provenance, "sign_record") as signing, self.assertRaises(archive.DrillError):
            prod.export(self.ram)
        signing.assert_not_called()
        self.assertEqual(list((self.ram.parent / "attestation").iterdir()), [])
        self.assertFalse((self.ram / "work").exists())

    def test_duplicate_r2_credentials_refused_before_client(self):
        (self.ram.parent / "attestation/manifest.json").write_bytes(provenance.canonical(
            {"record": {"ciphertext_sha256": "b"*64}}))
        with patch.dict(os.environ, MF_R2_ACCOUNT="a"*32, MF_WRITER_ID="same", MF_READER_ID="same",
                        MF_WRITER_SECRET="one", MF_READER_SECRET="two"), patch.object(prod.r2, "client") as client:
            with self.assertRaisesRegex(archive.DrillError, "Distinct"):
                prod.upload(self.ram)
            client.assert_not_called()

    def test_signer_interruption_removes_key_without_publishing(self):
        ciphertext = self.ram.parent / "outbox/backup.age"
        ciphertext.write_bytes(b"age-encryption.org/v1\n" + os.urandom(32))
        stamp = "2026-01-01T00:00:00Z"
        draft = ciphertext.with_name("draft.json")
        draft.write_bytes(provenance.canonical(provenance.make_record(
            archive.digest(ciphertext), self.policy, stamp, stamp)))
        prod.signer(self.vault)
        with patch.dict(os.environ, MF_EXPORT_COMMITMENT=archive.digest(draft)), \
                patch.object(provenance, "sign_record", side_effect=KeyboardInterrupt), \
                self.assertRaises(KeyboardInterrupt):
            prod.sign(self.vault)
        self.assertFalse((self.vault / "producer").exists())
        self.assertEqual(list((self.ram.parent / "attestation").iterdir()), [])

    def test_signer_rechecks_frozen_pair_receipt_policy_and_single_use(self):
        ciphertext = self.ram.parent / "outbox/backup.age"
        draft = ciphertext.with_name("draft.json")
        envelope = self.ram.parent / "attestation/manifest.json"
        ciphertext.write_bytes(b"age-encryption.org/v1\n" + os.urandom(48))
        checksum = archive.digest(ciphertext)
        record = provenance.make_record(checksum, self.policy, "2026-01-01T00:00:00Z", "2026-01-01T00:00:01Z")
        for case in ("receipt", "source", "recipient", "checksum", "format", "window", "policy", "valid"):
            with self.subTest(case=case):
                pin = dict(record)
                if case == "source": pin["source"] = "supabase:" + "b"*20
                if case == "recipient": pin["recipient"] = "age1" + "p"*58
                if case == "checksum": pin["ciphertext_sha256"] = "0"*64
                if case == "format": pin["format"] = provenance.LEGACY_FORMAT
                if case == "window": pin["export_started_utc"] = "2100-01-01T00:00:00Z"
                draft.write_bytes(provenance.canonical(pin))
                self.anchor()
                with patch.dict(os.environ, MF_SIGNER_B64=base64.b64encode(self.key.read_bytes()).decode()):
                    prod.signer(self.vault)
                if case == "policy":
                    with (self.vault / "policy.json").open("ab") as output:
                        output.write(b" ")
                with patch.dict(os.environ, MF_EXPORT_COMMITMENT="0"*64 if case == "receipt" else archive.digest(draft)):
                    if case == "valid":
                        self.assertEqual(prod.sign(self.vault), checksum)
                        with archive.private_temp() as stage:
                            provenance.verify(provenance.read_json(envelope), checksum, self.policy, Path(stage))
                        with self.assertRaises((OSError, archive.DrillError)):
                            prod.sign(self.vault)
                    else:
                        with self.assertRaises(archive.DrillError):
                            prod.sign(self.vault)
                        self.assertFalse(envelope.exists())
                self.assertFalse((self.vault / "producer").exists())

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
        prod.signer(self.vault)
        with patch.dict(os.environ, HOME=str(self.ram / "home"), MONEYFLOW_AGE_BIN=str(age), MONEYFLOW_SUPABASE_BIN=str(cli)):
            commitment = prod.export(self.ram)
        with patch.dict(os.environ, MF_EXPORT_COMMITMENT=commitment):
            prod.sign(self.vault)
        self.assertFalse((self.vault / "producer").exists())
        cipher = self.ram.parent / "outbox/backup.age"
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
    def dump_request(self, mode, home):
        fixture = Path(__file__).with_name("test_fixtures") / "supabase-3.4.0-dump.json"
        script = json.loads(fixture.read_text(encoding="utf-8"))["scripts"][mode]
        options = helper.DUMP_OPTIONS[hashlib.sha256(script.encode()).hexdigest()]
        connection = dict(PGHOST="fixture.invalid", PGPORT="5432", PGUSER="synthetic", PGDATABASE="postgres")
        env = dict(HOME=str(home), PGPASSWORD="fixture", **connection, **options)
        args = ["run", "--rm", "--network", "host", "--add-host", "host.docker.internal:host-gateway"]
        for key in ("PGPASSWORD", *connection, *options):
            args.extend(["-e", key])
        return [*args, helper.TAG, "bash", "-c", script, "--"], env

    def test_marker_requires_successful_broker_response(self):
        with archive.private_temp() as tmp:
            args, env = self.dump_request("role", tmp)
            env["SUPABASE_DB_PASSWORD"] = "fixture"
            marker = Path(tmp) / "roles.helper"
            with patch.dict(os.environ, env), patch.object(broker.socket, "AF_UNIX", 1, create=True), \
                    patch.object(broker.socket, "socket"), \
                    patch.object(broker, "request", side_effect=ValueError) as request:
                with self.assertRaises(ValueError):
                    broker.shim(args)
                self.assertFalse(marker.exists())
                request.side_effect = None
                broker.shim(args)
                self.assertTrue(marker.is_file())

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
        args, env = self.dump_request("role", "/private")
        env.update(PGPASSWORD="synthetic-password", SUPABASE_ACCESS_TOKEN="unrelated")
        argv, child = helper.invocation(args, "fixture", env)
        self.assertIn(helper.DIGEST, argv)
        self.assertIn("--pull=never", argv)
        self.assertIn("--log-driver=none", argv)
        self.assertNotIn("synthetic-password", argv)
        self.assertNotIn("PGPASSWORD", child)
        self.assertNotIn("SUPABASE_ACCESS_TOKEN", child)
        self.assertEqual(child["PGSSLMODE"], "verify-full")
        for bad in (["pull", helper.TAG], ["run","--rm","another:tag","true"],
                    [*args[:2], "-e","SUPABASE_ACCESS_TOKEN",*args[2:]]):
            with self.assertRaises(ValueError):
                helper.invocation(bad, "fixture", env)

    def test_only_reviewed_dump_scripts_and_options_reach_docker(self):
        for mode in ("role", "schema", "data"):
            with self.subTest(mode=mode), archive.private_temp() as tmp:
                args, env = self.dump_request(mode, tmp)
                self.assertIn(helper.DIGEST, helper.invocation(args, "fixture", env)[0])
                for bad, bad_env in [
                    ([*args[:-2], args[-2] + "\ntrue", "--"], env),
                    ([*args[:2], "-v", "/example:/example:ro", *args[2:]], env),
                    ([*args[:2], "-e", "EXTRA_FLAGS", *args[2:]], dict(env, EXTRA_FLAGS="unexpected")),
                    ([*args[:2], "-e", "PGSSLROOTCERT", *args[2:]], dict(env, PGSSLROOTCERT="/other")),
                    ([*args[:-2], helper.INLINE_CA + args[-2], "--"], env),
                    (args, dict(env, PGPORT="invalid")),
                ]:
                    with patch.dict(os.environ, bad_env), patch.object(broker.socket, "socket") as connect:
                        with self.assertRaises(ValueError):
                            broker.shim(bad)
                        connect.assert_not_called()
                self.assertEqual(list(Path(tmp).iterdir()), [])
