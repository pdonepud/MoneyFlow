"""Restore only into a fresh, explicitly approved local Supabase recovery container."""
import argparse
import secrets
import re
import shutil
import sys
import zipfile
from pathlib import Path

from resources import Limits, open_regular, regular, copy_limited, bounded_command
from backup_archive import (LEGACY_FORMAT, FORMAT, private_key, AGE_VERSION, HEX, DrillError, checked_tool, digest, external,
                            private_temp, run, unpack)

import provenance
from recovery_target import docker, verify_target, query, SOCKET


HERE = Path(__file__).resolve().parent

FRESH = """
DO $guard$ BEGIN
  IF NOT pg_try_advisory_xact_lock(714521, 1) THEN
    RAISE EXCEPTION 'Recovery already running';
  END IF;
  IF current_database() <> 'postgres' OR current_user <> 'postgres' OR inet_client_addr() IS NOT NULL
     OR EXISTS (SELECT FROM pg_stat_activity WHERE backend_type='client backend' AND pid<>pg_backend_pid())
     OR EXISTS (SELECT FROM auth.users) OR EXISTS (SELECT FROM auth.identities)
     OR EXISTS (SELECT FROM pg_class WHERE relnamespace='public'::regnamespace
                AND relkind IN ('r','p','S','v','m','f'))
     OR to_regprocedure('public.consume_advisor_quota()') IS NOT NULL THEN
    RAISE EXCEPTION 'Target must be an empty disposable Supabase baseline';
  END IF;
END $guard$;
"""


def include_dump(script, source):
    # Recent pg_dump versions enclose a dump in their own random
    # psql restriction pair. Replace only that outer framing with our session
    # restriction. Preserve all SQL, COPY rows and function bodies byte-for-byte.
    with source.open("rb") as stream:
        first = last = None
        for line in stream:
            value = line.strip()
            if value and not value.startswith(b"--"):
                offset = stream.tell() - len(line)
                if first is None:
                    first = (offset, value)
                last = (offset, value)
        skip = set()
        if first and re.fullmatch(rb"\\restrict [A-Za-z0-9]+", first[1]):
            if last[1] != first[1].replace(b"\\restrict", b"\\unrestrict", 1):
                raise DrillError("Incomplete pg_dump restriction framing")
            skip.update((first[0], last[0]))
        stream.seek(0)
        for line in stream:
            if stream.tell() - len(line) not in skip:
                script.write(line)
        script.write(b"\n")


def contract_assertion():
    check = (HERE / "verify_permissions.sql").read_text(encoding="utf-8").strip().removesuffix(";")
    return ("DO $contract$ BEGIN IF (" + check + ") IS DISTINCT FROM TRUE THEN "
            "RAISE EXCEPTION 'MoneyFlow security contract failed'; END IF; END $contract$;")


def transaction(stage, parity, token, version=FORMAT):
    if not HEX.fullmatch(parity) or not HEX.fullmatch(token):
        raise DrillError("Invalid catalog checksum")
    path = stage / "restore.psql"
    with path.open("xb") as script:
        def sql(statement):
            script.write(statement.encode("utf-8") + b"\n")

        def include(source):
            with source.open("rb") as stream:
                shutil.copyfileobj(stream, script)
            script.write(b"\n")

        sql("\\restrict " + token)
        sql("BEGIN;\nSAVEPOINT mf_" + token[:40] + ";")
        sql(FRESH)
        include_dump(script, stage / "roles.sql")
        include_dump(script, stage / "schema.sql")
        sql("SET LOCAL session_replication_role = replica;")
        include_dump(script, stage / "data.sql")
        sql("SET LOCAL session_replication_role = origin;\nRESET search_path;")
        include(HERE / "reconcile_permissions.sql")
        sql(contract_assertion())
        catalog = (HERE / "catalog.sql").read_text(encoding="utf-8").strip().removesuffix(";")
        if version == LEGACY_FORMAT:
            catalog += " WHERE kind NOT IN ('index','view','view_acl')"
        sql("DO $check$ BEGIN IF (" + catalog + ") IS DISTINCT FROM '" + parity +
            "' THEN RAISE EXCEPTION 'Source and restored catalogs differ'; END IF; END $check$;")
        # An early transaction boundary invalidates the original savepoint.
        sql("RELEASE SAVEPOINT mf_" + token[:40] + ";")
        sql("CREATE TABLE moneyflow_recovery.completed (receipt text NOT NULL);")
        sql("INSERT INTO moneyflow_recovery.completed VALUES ('" + token + "');")
        sql("COMMIT;")
    return path


def recover(args):
    archive, identity = external(args.backup), external(args.identity)
    if archive.suffix != ".age" or not HEX.fullmatch(args.sha256) or not identity.is_file():
        raise DrillError("Expected an encrypted backup, trusted SHA-256 and age identity")
    age = checked_tool("age", AGE_VERSION, "MONEYFLOW_AGE_BIN")
    with private_temp() as tmp:
        stage = Path(tmp)
        # Pin the bytes hashed and decrypted, even if the original path is replaced.
        encrypted = stage / "input.age"
        limits = Limits.configured()
        length = regular(archive).st_size
        limits.space(stage, 0, limits.recovery_bytes(length))
        with open_regular(archive) as src, encrypted.open("xb") as dst:
            copy_limited(src, dst, length)
        if digest(encrypted) != args.sha256:
            raise DrillError("Ciphertext checksum mismatch")
        policy = provenance.policy_at(args.policy, archive)
        signed = provenance.read_json(provenance.sidecar(archive))
        provenance.verify(signed, args.sha256, policy, stage)
        receipt = provenance.read_json(external(args.receipt))
        cid = verify_target(args.project, args.approve_disposable, receipt)
        plaintext = stage / "plaintext.zip"
        bounded_command([age, "-d", "-i", private_key(identity), encrypted], plaintext, length)
        version = signed["record"]["format"]
        parity = unpack(plaintext, stage, version)
        token = secrets.token_hex(32)
        script = transaction(stage, parity, token, version)
        verify_target(args.project, cid, receipt)
        # One committed claim, outside the restore transaction. Concurrent callers
        # and retries after partial execution must use a newly provisioned target.
        query(cid, "CREATE SCHEMA moneyflow_recovery")

        with script.open("rb") as stream:
            docker("exec", "--user", "postgres", "-i", cid, "psql", "-Xq", "--no-password",
                   "--set", "ON_ERROR_STOP=1", "-h", SOCKET,
                   "-U", "postgres", "-d", "postgres", "--file=-", stdin=stream)
        if query(cid, "SELECT receipt FROM moneyflow_recovery.completed") != token:
            raise DrillError("Final committed recovery receipt missing")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for flag in ("project", "approve-disposable", "backup", "identity", "sha256", "receipt", "policy"):
        parser.add_argument("--" + flag, required=True)
    try:
        recover(parser.parse_args())
        print("Recovery committed. Catalog parity and MoneyFlow permission checks passed.")
    except DrillError as exc:
        sys.exit(str(exc))
    except (OSError, ValueError, KeyError, zipfile.BadZipFile) as exc:
        sys.exit("Recovery failed: " + type(exc).__name__)


if __name__ == "__main__":
    main()
