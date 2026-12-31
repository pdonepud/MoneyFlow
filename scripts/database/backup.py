"""Create a private encrypted Supabase logical backup. See docs/DATABASE_BACKUP_AND_RECOVERY.md."""
import argparse
import json
import os
import re
import shutil
import sys
import tomllib
from datetime import datetime, timezone
from pathlib import Path

from backup_archive import (AGE_VERSION, CLI_VERSION, HEX, DrillError, checked_tool, external,
                            private_temp, recipient_key, run, seal)

from resources import Limits, bounded_command, regular
import provenance
import recovery_target

SQL = Path(__file__).with_name("catalog.sql")


def local_source(project, port):
    cid, labels, ports = recovery_target.inspect("container", "supabase_db_" + project,
                                                 ["Id", "Config.Labels", "NetworkSettings.Ports"])
    bindings = (ports or {}).get("5432/tcp") or []
    if (not HEX.fullmatch(cid) or (labels or {}).get("com.supabase.cli.project") != project
        or not bindings or any(item.get("HostIp") not in ("127.0.0.1", "::1")
                               or item.get("HostPort") != str(port) for item in bindings)):
        raise DrillError("Local project and configured database port must identify the same loopback source")
    return cid


def dump_network(local_project):
    if local_project and (os.name == "nt" or recovery_target.docker(
            "info", "--format", "{{.OperatingSystem}}", capture=True) == "Docker Desktop"):
        return ["--network-id", "bridge"]
    return []


def query_rows(raw):
    result = json.loads(raw)
    if isinstance(result, dict):
        return result.get("rows")
    if isinstance(result, list) and len(result) == 1 and isinstance(result[0], dict) and "rows" in result[0]:
        return result[0]["rows"]
    return result


def cli_scratch_bytes(directory):
    total = 0
    for entry in Path(directory).iterdir():
        external(entry)  # Reject links and reparse points before descending.
        total += cli_scratch_bytes(entry) if entry.is_dir() else regular(entry).st_size
    return total


def fingerprint(cli, target, workdir, env):
    raw = run([cli, "db", "query", *target, "--read-only", "--file", SQL, "--output", "json"],
              capture=True, cwd=workdir, env=env)
    rows = query_rows(raw)
    if isinstance(rows, list) and len(rows) == 1 and isinstance(rows[0], dict):
        value = rows[0].get("catalog_sha256")
        if isinstance(value, str) and HEX.fullmatch(value):
            return value
    raise DrillError("Expected one catalog fingerprint from the source")


def create(args):
    def publish(encrypted, output, checksum, policy, started, finished):
        provenance.publish(encrypted, output, checksum, policy, args.signing_key, started, finished)
    return export_ciphertext(args, publish)


def export_ciphertext(args, publish):
    recipient = recipient_key(os.environ.get("MONEYFLOW_AGE_RECIPIENT"))
    output = external(args.output)
    if output.suffix != ".age" or not output.parent.is_dir() or output.exists():
        raise DrillError("Choose a new .age file in an existing private directory")
    workdir = external(args.workdir)
    if not (workdir / "supabase" / "config.toml").is_file():
        raise DrillError("Expected an explicit Supabase CLI workdir")
    target = ["--workdir", workdir]
    env = {}
    if args.remote_project:
        if not re.fullmatch(r"[a-z]{20}", args.remote_project):
            raise DrillError("Expected a hosted Supabase project reference")
        target.append("--remote=" + args.remote_project)
        env = {k: os.environ[k] for k in ("SUPABASE_ACCESS_TOKEN","SUPABASE_DB_PASSWORD") if k in os.environ}
    else:
        config = external(workdir / "supabase" / "config.toml")
        with config.open("rb") as stream:
            settings = tomllib.load(stream)
            project = settings.get("project_id")
        if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,62}", args.local_project) or args.local_project != project:
            raise DrillError("Local project must match project_id in the isolated config")
        if os.environ.get("SUPABASE_STACK"):
            raise DrillError("Unset SUPABASE_STACK to select the explicit workdir's default database")
        port = settings.get("db", {}).get("port", 54322)
        source_cid = local_source(project, port)
        env["DOCKER_HOST"] = recovery_target.ENDPOINT
    policy = provenance.policy_at(args.policy, output)
    source = "supabase:" + args.remote_project if args.remote_project else "local:" + args.local_project
    if policy["source"] != source or policy["recipient"] != recipient:
        raise DrillError("Source and recipient must match the independent trust policy")
    age = checked_tool("age", AGE_VERSION, "MONEYFLOW_AGE_BIN")
    cli = checked_tool("supabase", CLI_VERSION, "MONEYFLOW_SUPABASE_BIN")
    # age itself validates the Bech32 checksum and recipient before any export.
    run([age, "-r", recipient], stdin=None)
    limits = Limits.configured()
    with private_temp() as tmp:
        stage = Path(tmp)
        with private_temp(stage) as cli_tmp:
            # The Windows CLI extracts a bundled native module on its first DB query.
            env.update(TMP=cli_tmp, TEMP=cli_tmp, TMPDIR=cli_tmp)

            before = fingerprint(cli, target, workdir, env)
            # Reject an unsafe source even if a target would faithfully reproduce it.
            answer = run([cli, "db", "query", *target, "--read-only", "--file",
                          SQL.with_name("verify_permissions.sql"), "--output", "json"], capture=True, cwd=workdir, env=env)
            if query_rows(answer) != [{"contract_ok": True}]:
                raise DrillError("Source fails the MoneyFlow security contract")
            dump_target = [*target, *dump_network(args.local_project)]
            used = 0
            started = datetime.now(timezone.utc).isoformat()
            for name, flags in [
                ("roles.sql", ["--role-only"]),
                ("schema.sql", []),
                ("data.sql", ["--data-only", "--use-copy", "-x", "storage.buckets_vectors",
                              "-x", "storage.vector_indexes"]),
            ]:
                try:
                    available = limits.scratch - used - cli_scratch_bytes(cli_tmp)
                    remaining = min(limits.member, limits.aggregate - used, available, shutil.disk_usage(stage).free)
                    if remaining <= 0:
                        raise DrillError("Export exceeds configured limits")
                    used += bounded_command([cli, "db", "dump", *dump_target, *flags], stage / name,
                                            remaining, cwd=workdir, env=env)
                except DrillError as exc:
                    raise DrillError(f"{name} export failed: {exc}") from None
            finished = datetime.now(timezone.utc).isoformat()
            if fingerprint(cli, target, workdir, env) != before:
                raise DrillError("Source catalog or row counts changed during export; retry in a quiet window")
            limits.space(stage, used + cli_scratch_bytes(cli_tmp), 0)
        if args.local_project and local_source(project, port) != source_cid:
            raise DrillError("Local source container changed during export")
        with private_temp(output.parent) as publish_dir:
            encrypted = Path(publish_dir) / "backup.age"
            checksum = seal(stage, encrypted, recipient, age, before)
            publish(encrypted, output, checksum, policy, started, finished)
        return checksum


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workdir", required=True)
    target = parser.add_mutually_exclusive_group(required=True)
    target.add_argument("--local-project")
    target.add_argument("--remote-project", help="Explicit hosted source project reference")
    parser.add_argument("--output", required=True)
    parser.add_argument("--policy", required=True)
    parser.add_argument("--signing-key", required=True)
    args = parser.parse_args()
    try:
        print("Ciphertext SHA-256:", create(args))
    except DrillError as exc:
        sys.exit(str(exc))
    except (OSError, ValueError) as exc:
        sys.exit("Backup failed: " + type(exc).__name__)


if __name__ == "__main__":
    main()
