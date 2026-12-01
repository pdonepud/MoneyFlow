"""Transfer signed MoneyFlow backups to a fixed private R2 bucket."""
import argparse
from contextlib import closing, ExitStack
from getpass import getpass, GetPassWarning
import logging
import os
from pathlib import Path
import re
import sys
import uuid
import warnings

import provenance
from backup_archive import digest, external, private_temp, HEX
from resources import copy_limited, DrillError, Limits, open_regular, regular

BUCKET = "moneyflow-backups"
ARCHIVE = "/backup.age"
RECORD = ARCHIVE + ".manifest.json"


def location(prefix, run_id):
    if prefix not in ("completed", "synthetic") or not re.fullmatch("[0-9a-f]{32}", run_id):
        raise DrillError("Invalid object prefix or run ID")
    return f"{prefix}/{run_id}"


def credentials(role):
    if not sys.stdin.isatty():
        raise DrillError("Use a separate interactive operator terminal")
    with warnings.catch_warnings():
        warnings.simplefilter("error", GetPassWarning)
        pair = (getpass(f"{role} access key ID: "), getpass(f"{role} secret access key: "))
    if not all(pair):
        raise DrillError("Both credential fields are required")
    return pair


def client(account, pair):
    import boto3
    from botocore.config import Config
    from botocore.session import Session

    session = Session()
    for setting in ("config_file", "credentials_file"):
        session.set_config_variable(setting, os.devnull)
    session.set_config_variable("csm_enabled", False)
    sdk = boto3.Session(botocore_session=session)
    return sdk.client("s3", region_name="auto",
                        endpoint_url=f"https://{account}.r2.cloudflarestorage.com",
                        aws_access_key_id=pair[0], aws_secret_access_key=pair[1],
                        verify=True, config=Config(signature_version="s3v4", proxies={},
                        request_checksum_calculation="when_required",
                        response_checksum_validation="when_required",
                        s3={"addressing_style": "path"}))


def fetch(reader, key, path, ciphertext):
    response = reader.get_object(Bucket=BUCKET, Key=key)
    with closing(response["Body"]) as body:
        length = response["ContentLength"]
        if ciphertext:
            limits = Limits.configured()
            limits.space(path.parent, 0, limits.recovery_bytes(length))
        elif not 0 < length <= 16384:
            raise DrillError("Invalid completion record length")
        with path.open("xb") as dst:
            if copy_limited(body, dst, length) != length:
                raise DrillError("Truncated object")


def put(writer, key, stream, size):
    writer.put_object(Bucket=BUCKET, Key=key, Body=stream, ContentLength=size, IfNoneMatch="*")


def transfer(writer, reader, base, archive, policy, checksum):
    with private_temp(archive.parent) as tmp:
        stage = Path(tmp)
        record = stage / "record.json"
        blob = stage / "download.age"
        if writer is None:
            fetch(reader, base + RECORD, record, False)
            envelope = provenance.read_json(record)
        else:
            envelope = provenance.read_json(provenance.sidecar(archive))
        provenance.verify(envelope, checksum, policy, stage)
        if writer is not None:
            pinned = stage / "upload.age"
            limits = Limits.configured()
            with open_regular(archive) as src, pinned.open("xb") as dst:
                size = os.fstat(src.fileno()).st_size
                limits.space(stage, 0, limits.recovery_bytes(size))
                if size > 5 * 1000**3:
                    raise DrillError("Single PUT size exceeded")
                if copy_limited(src, dst, size) != size:
                    raise DrillError("Local ciphertext changed during copy")
            if digest(pinned) != checksum:
                raise DrillError("Local ciphertext checksum mismatch")
            with pinned.open("rb") as stream:
                put(writer, base + ARCHIVE, stream, size)
            pinned.unlink()
        fetch(reader, base + ARCHIVE, blob, True)
        if digest(blob) != checksum:
            raise DrillError("Downloaded ciphertext checksum mismatch")
        if writer is not None:
            record.write_bytes(provenance.canonical(envelope))
            with record.open("rb") as stream:
                put(writer, base + RECORD, stream, regular(record).st_size)
        else:
            manifest = provenance.sidecar(archive)
            os.link(record, manifest)
            try:
                os.link(blob, archive)
            except BaseException:
                manifest.unlink()
                raise


def main():
    logging.disable(logging.CRITICAL)
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("operation", choices=("upload", "download", "cleanup"))
    p.add_argument("--account", required=True)
    p.add_argument("--prefix", choices=("synthetic", "completed"), required=True)
    p.add_argument("--id")
    p.add_argument("--archive")
    p.add_argument("--policy")
    p.add_argument("--sha256")
    a = p.parse_args()
    if not re.fullmatch("[0-9a-f]{32}", a.account):
        p.error("Expected a Cloudflare account ID")
    uploading = a.operation == "upload"
    if uploading == bool(a.id):
        p.error("Supply --id only for download or cleanup")
    base = location(a.prefix, uuid.uuid4().hex if uploading else a.id)
    if a.operation == "cleanup" and a.prefix != "synthetic":
        p.error("Cleanup requires the synthetic prefix")
    if a.operation != "cleanup":
        if not a.archive or not a.policy or not HEX.fullmatch(a.sha256 or ""):
            p.error("Supply --archive, --policy and trusted --sha256")
        archive = external(a.archive)
        if archive.suffix != ".age":
            p.error("Expected an .age file")
        policy = provenance.policy_at(a.policy, archive)
    with ExitStack() as stack:
        writer = None
        if a.operation != "download":
            write_pair = credentials("Writer")
            writer = stack.enter_context(closing(client(a.account, write_pair)))
        if a.operation == "cleanup":
            for suffix in (RECORD, ARCHIVE):
                writer.delete_object(Bucket=BUCKET, Key=base + suffix)
            return
        read_pair = credentials("Read-only")
        if writer is not None and read_pair[0] == write_pair[0]:
            raise DrillError("Use distinct writer and reader keys")
        reader = stack.enter_context(closing(client(a.account, read_pair)))
        print("Run path:", base, flush=True)
        transfer(writer, reader, base, archive, policy, a.sha256)
        print("Verified", a.operation, base, a.sha256)


if __name__ == "__main__":
    try:
        main()
    except DrillError as exc:
        sys.exit(str(exc))
    except ModuleNotFoundError:
        sys.exit("Install the approved boto3 operator dependency first")
    except Exception as exc:
        sys.exit("Transfer failed: " + type(exc).__name__)
