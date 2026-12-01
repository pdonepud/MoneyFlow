"""Synthetic Stage A regressions; the signing tests use real OpenSSH SSHSIG."""
import json
import unittest
from argparse import Namespace
from pathlib import Path
from unittest.mock import patch

import backup_archive as a
import provenance as p
import recover
import recovery_target as t


class ProvenanceTests(unittest.TestCase):
    def setUp(self):
        ctx = a.private_temp()
        self.addCleanup(ctx.cleanup)
        self.root = Path(ctx.name)
        self.storage = self.root / "objects"
        self.storage.mkdir()
        self.key = self.root / "test-signing-key"
        a.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", self.key])
        public = " ".join(Path(str(self.key)+".pub").read_text().split()[:2])
        self.policy = dict(source="local:fixture", recipient="age1"+"q"*58, producer_key=public)
        self.encrypted = self.root / "synthetic-input"
        self.encrypted.write_bytes(b"synthetic opaque envelope for signature tests")
        self.out = self.storage / "fixture.age"
        self.checksum = a.digest(self.encrypted)
        p.publish(self.encrypted, self.out, self.checksum, self.policy, self.key, "2020-01-01T00:00:00+00:00", "2020-01-01T00:00:00+00:00")
        self.args = Namespace(backup=self.out, identity=self.key, sha256=self.checksum,
                              policy=self.root / "trust.json", project="unused",
                              receipt=self.root / "unused", approve_disposable="")
        self.args.receipt.write_text("{}")
        self.args.policy.write_text(json.dumps(self.policy))

    def rejected_before_target_or_decryption(self):
        with patch.object(recover, "checked_tool"), patch.object(recover, "bounded_command") as decrypt, \
                patch.object(recover, "verify_target") as target:
            with self.assertRaises((a.DrillError, ValueError, OSError)):
                recover.recover(self.args)
            target.assert_not_called()
            decrypt.assert_not_called()

    def test_signed_record(self):
        p.verify(p.read_json(p.sidecar(self.out)), self.checksum, self.policy, self.root)

    def test_unsigned(self):
        p.sidecar(self.out).unlink()
        self.rejected_before_target_or_decryption()

    def test_wrong_producer(self):
        other = self.root / "different-key"
        a.run(["ssh-keygen","-q","-t","ed25519","-N","","-f",other])
        self.policy["producer_key"] = " ".join(Path(str(other)+".pub").read_text().split()[:2])
        self.args.policy.write_text(json.dumps(self.policy))
        self.rejected_before_target_or_decryption()

    def test_unexpected_source(self):
        self.policy["source"] = "local:other"
        self.args.policy.write_text(json.dumps(self.policy))
        self.rejected_before_target_or_decryption()

    def test_unexpected_recipient(self):
        self.policy["recipient"] = "age1"+"p"*58
        self.args.policy.write_text(json.dumps(self.policy))
        self.rejected_before_target_or_decryption()

    def test_modified_timestamp(self):
        path = p.sidecar(self.out)
        envelope = p.read_json(path)
        envelope["record"]["created_utc"] = "2020-01-01T00:00:00+00:00"
        path.write_text(json.dumps(envelope))
        self.rejected_before_target_or_decryption()

    def test_substitution_with_consistent_hashes(self):
        path = p.sidecar(self.out)
        env = p.read_json(path)
        self.out.write_bytes(b"replacement ciphertext")
        self.args.sha256 = env["record"]["ciphertext_sha256"] = a.digest(self.out)
        path.write_text(json.dumps(env))
        self.rejected_before_target_or_decryption()


class IsolationTests(unittest.TestCase):
    def setUp(self):
        self.host = dict(NetworkMode="none", PublishAllPorts=False, PortBindings={}, Privileged=False,
                         CapAdd=None, CapDrop=["ALL"], Devices=[], DeviceRequests=None, PidMode="",
                         IpcMode="private", VolumesFrom=None, SecurityOpt=["no-new-privileges"])
        self.mount = dict(Type="volume", Name="fixture", Destination=t.DATA, RW=True)

    def test_exact_profile(self):
        t.check_isolation(self.host, {"none":{}}, {}, [self.mount], "fixture")

    def test_privileged_execution_and_capabilities(self):
        for field, value in (("Privileged",True),("CapAdd",["NET_ADMIN"]),("CapDrop",[]),
                             ("PidMode","host"),("IpcMode","host"),("SecurityOpt",[])):
            with self.subTest(field=field), self.assertRaises(a.DrillError):
                t.check_isolation({**self.host,field:value}, {"none":{}}, {}, [self.mount], "fixture")

    def test_host_socket_and_extra_mount(self):
        for dest in (t.SOCKET, "/var/run/docker.sock", "/extra"):
            with self.subTest(dest=dest), self.assertRaises(a.DrillError):
                t.check_isolation(self.host, {"none":{}}, {}, [self.mount,dict(Destination=dest)], "fixture")

    def test_network_and_ports(self):
        for nets, ports in (({"bridge":{}},{}),({"none":{}, "extra":{}},{}),({"none":{}},{"5432/tcp":[]})):
            with self.subTest(nets=nets, ports=ports), self.assertRaises(a.DrillError):
                t.check_isolation(self.host,nets,ports,[self.mount],"fixture")

    def test_alternate_data_directory_or_tcp(self):
        for row in ("/other|123||t", t.DATA+"|123|localhost|t"):
            with patch.object(t, "query", return_value=row), self.assertRaises(a.DrillError):
                t.cluster("fixture")

    def test_changed_cluster_identity(self):
        project = "moneyflow-recovery-"+"1"*12
        cid, nonce = "a"*64, "b"*64
        label = {t.LABEL:nonce, "com.supabase.cli.project":project}
        mount = dict(self.mount, Name="supabase_db_"+project)
        responses = [[cid,label,"image","postgres",True,self.host,{"none":{}},{},[mount]],
                     [[t.IMAGE]],["local",{},label]]
        with patch.object(t,"inspect",side_effect=responses), patch.object(t,"docker",return_value=cid), \
                patch.object(t,"cluster",return_value="456"), self.assertRaisesRegex(a.DrillError,"cluster"):
            t.verify_target(project,cid,dict(project=project,container=cid,nonce=nonce,cluster="123"))
