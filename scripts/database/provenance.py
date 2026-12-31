"""OpenSSH SSHSIG producer attestation. The policy comes from the recovery operator."""
import base64
import json
import os
import re
from datetime import datetime, timezone
from pathlib import Path

from backup_archive import FORMAT, LEGACY_FORMAT, HEX, DrillError, external, private_key, private_temp, recipient_key, run
from resources import open_regular, utc, json_object

NAMESPACE = "moneyflow.database-backup.v1"
CONSISTENCY = "separate-role-schema-data-snapshots"
PRINCIPAL = "moneyflow-backup"


def read_json(path):
    with open_regular(path) as stream:
        raw = stream.read(16385)
    if len(raw) > 16384:
        raise DrillError("Oversized metadata")
    return json_object(raw)


def policy_at(path, archive):
    path = external(path)
    if path.parent == archive.parent:
        raise DrillError("Keep the trusted policy separate from backup storage")
    return validate_policy(read_json(path))


def validate_policy(policy):
    if set(policy) != {"source", "recipient", "producer_key"} or not all(isinstance(v, str) for v in policy.values()):
        raise DrillError("Invalid trust policy fields")
    if not re.fullmatch(r"(local:[a-z0-9][a-z0-9_-]{0,62}|supabase:[a-z]{20})", policy["source"]):
        raise DrillError("Invalid source identity")
    recipient_key(policy["recipient"])
    if not re.fullmatch(r"ssh-ed25519 [A-Za-z0-9+/]+={0,2}", policy["producer_key"]):
        raise DrillError("Expected one pinned OpenSSH Ed25519 public key")
    return policy


def sidecar(output):
    return external(str(output) + ".manifest.json")


def canonical(record):
    return json.dumps(record, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("ascii")


def validate_record(record, checksum, policy):
    fields = {"source", "recipient", "format", "created_utc", "ciphertext_sha256"}
    version = record.get("format")
    if version == FORMAT:
        fields.update(("export_started_utc","export_finished_utc","consistency"))
    if (version not in (FORMAT, LEGACY_FORMAT) or set(record) != fields
            or not all(isinstance(value,str) for value in record.values())):
        raise DrillError("Invalid signed fields")
    if (record["source"], record["recipient"]) != (policy["source"], policy["recipient"]):
        raise DrillError("Unexpected backup source or recipient")
    if record["ciphertext_sha256"] != checksum or not HEX.fullmatch(checksum):
        raise DrillError("Signed ciphertext checksum mismatch")
    timestamp = utc(record["created_utc"])
    if version == FORMAT and (record["consistency"] != CONSISTENCY or not
            utc(record["export_started_utc"]) <= utc(record["export_finished_utc"]) <= timestamp):
        raise DrillError("Invalid signed export window")


def verify(envelope, checksum, policy, stage):
    if set(envelope) != {"record", "signature"}:
        raise DrillError("Signed manifest required")
    record = envelope["record"]
    if not isinstance(record, dict) or not isinstance(envelope["signature"], str):
        raise DrillError("Invalid signed record")
    validate_record(record, checksum, policy)
    allowed = stage / "allowed_signers"
    allowed.write_text(PRINCIPAL + " " + policy["producer_key"] + "\n", encoding="ascii")
    sig = stage / "verify.sig"
    sig.write_bytes(base64.b64decode(envelope["signature"], validate=True))
    msg = stage / "verify.json"
    msg.write_bytes(canonical(record))
    with msg.open("rb") as stream:
        run(["ssh-keygen", "-Y", "verify", "-n", NAMESPACE, "-I", PRINCIPAL,
             "-f", allowed, "-s", sig], stdin=stream)


def make_record(checksum, policy, started, finished):
    return dict(source=policy["source"], recipient=policy["recipient"], format=FORMAT,
                  export_started_utc=started, export_finished_utc=finished, consistency=CONSISTENCY,
                  created_utc=datetime.now(timezone.utc).isoformat(), ciphertext_sha256=checksum)


def sign_record(record, checksum, policy, signing_key, stage):
    validate_record(record, checksum, policy)
    msg = stage / "record"
    msg.write_bytes(canonical(record))
    run(["ssh-keygen", "-Y", "sign", "-f", private_key(signing_key), "-n", NAMESPACE, msg])
    env = dict(record=record, signature=base64.b64encode((stage / "record.sig").read_bytes()).decode("ascii"))
    verify(env, checksum, policy, stage)
    return env


def publish(encrypted, output, checksum, policy, signing_key, started, finished):
    record = make_record(checksum, policy, started, finished)
    with private_temp(output.parent) as tmp:
        stage = Path(tmp)
        env = sign_record(record, checksum, policy, signing_key, stage)
        envelope = stage / "manifest.json"
        envelope.write_bytes(canonical(env))
        manifest = sidecar(output)
        # Publish ciphertext last. Neither existing file can be overwritten.
        os.link(envelope, manifest)
        try:
            os.link(encrypted, output)
        except BaseException:
            manifest.unlink()
            raise
