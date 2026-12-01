"""Provision and attest a one-use local PostgreSQL target with a managed Auth baseline."""
import argparse
import json
import os
import re
import secrets
import sys
import time
from pathlib import Path

from backup_archive import HEX, DrillError, external, run

PG_DIGEST = "sha256:0b64586fb84124b9070525a6528616594a1aa84a75d84cd4c3d43acc8de3ba92"
IMAGE = "public.ecr.aws/supabase/postgres@" + PG_DIGEST
AUTH = "public.ecr.aws/supabase/gotrue@sha256:ba8c0c82c574756c835c696df2a2c698020cc408a42034013d3712e34de7964d"
DATA = "/var/lib/postgresql/data"
SOCKET = "/var/run/postgresql"
LABEL = "org.moneyflow.recovery.instance"

ENDPOINT = "npipe:////./pipe/docker_engine" if os.name == "nt" else "unix:///var/run/docker.sock"


def docker(*args, **kwargs):
    return run(["docker", "--host", ENDPOINT, *args], **kwargs)


def inspect(kind, obj, fields):
    template = "\n".join("{{json ." + field + "}}" for field in fields)
    lines = docker(kind, "inspect", "--format", template, obj, capture=True).splitlines()
    return [json.loads(line) for line in lines]


def query(cid, sql, *, user="postgres"):
    return docker("exec", "--user", "postgres", cid, "psql", "-XqAtw", "-v", "ON_ERROR_STOP=1",
                  "-h", SOCKET, "-U", user, "-d", "postgres", "-c", sql, capture=True)


def check_isolation(host, networks, ports, mounts, volume):
    if (host["NetworkMode"] != "none" or set(networks) != {"none"} or ports or host["PortBindings"]
        or host["PublishAllPorts"] or host["Privileged"] or host["CapAdd"] or host["CapDrop"] != ["ALL"]
        or host["Devices"] or host["DeviceRequests"] or host["PidMode"] or host["IpcMode"] != "private"
        or host["VolumesFrom"] or host.get("Binds") or host.get("Tmpfs") or host.get("UTSMode") == "host"
        or host["SecurityOpt"] not in (["no-new-privileges"], ["no-new-privileges=true"])):
        raise DrillError("Unsafe recovery container configuration")
    if len(mounts) != 1:
        raise DrillError("Unexpected recovery container mount")
    m = mounts[0]
    if (m["Type"], m.get("Name"), m["Destination"], m["RW"]) != ("volume", volume, DATA, True):
        raise DrillError("Expected the dedicated data volume")


def cluster(cid):
    value = query(cid, """SELECT current_setting('data_directory'), system_identifier,
        current_setting('listen_addresses'), inet_client_addr() IS NULL
        FROM pg_catalog.pg_control_system()""", user="supabase_admin")
    parts = value.split("|")
    if len(parts) != 4 or parts[0] != DATA or not re.fullmatch(r"[0-9]{1,20}", parts[1]) or parts[2:] != ["", "t"]:
        raise DrillError("Unexpected data directory, cluster identity or listening socket")
    if docker("exec", "--user", "postgres", cid, "realpath", DATA, capture=True) != DATA:
        raise DrillError("Data directory must be the mounted volume")
    return parts[1]


def baseline(cid):
    # Logical inventory of all dumpable databases, schemas, roles and rows.
    # Only the digest exits the isolated container. This stream is never executed.
    sql_dump = ("pg_dumpall -h " + SOCKET + " -U supabase_admin --no-role-passwords "
                "--restrict-key=MoneyFlowInventoryOnly | sha256sum")
    result = docker("exec", "--user", "postgres", cid, "bash", "-o", "pipefail", "-c", sql_dump, capture=True)
    checksum = result.split()[0]
    if not HEX.fullmatch(checksum):
        raise DrillError("Invalid target baseline fingerprint")
    return checksum


def verify_target(project, approval, receipt):
    if not re.fullmatch(r"moneyflow-recovery-[a-f0-9]{12}", project) or not HEX.fullmatch(approval):
        raise DrillError("Expected disposable project name and approved full container ID")
    if receipt["project"] != project or receipt["container"] != approval or not HEX.fullmatch(receipt["nonce"]):
        raise DrillError("Target does not match its provisioning receipt")
    name = "supabase_db_" + project
    cid, labels, image, user, running, host, networks, ports, mounts = inspect("container", name, [
        "Id", "Config.Labels", "Image", "Config.User", "State.Running", "HostConfig",
        "NetworkSettings.Networks", "NetworkSettings.Ports", "Mounts"])
    if cid != approval or not running or user != "postgres" or labels.get(LABEL) != receipt["nonce"] or labels.get("com.supabase.cli.project") != project:
        raise DrillError("Container identity mismatch")
    digests, = inspect("image", image, ["RepoDigests"])
    if IMAGE not in (digests or []):
        raise DrillError("Unexpected database image")
    check_isolation(host, networks, ports, mounts, name)
    driver, options, labels = inspect("volume", name, ["Driver", "Options", "Labels"])
    if driver != "local" or options or (labels or {}).get(LABEL) != receipt["nonce"]:
        raise DrillError("Unexpected recovery volume")
    if docker("ps", "-aq", "--no-trunc", "--filter", "volume=" + name, capture=True).splitlines() != [cid]:
        raise DrillError("Recovery volume is shared")
    if cluster(cid) != receipt["cluster"]:
        raise DrillError("Recovery cluster has changed")
    if baseline(cid) != receipt.get("baseline"):
        raise DrillError("Target differs from its newly provisioned baseline")
    return cid


def wait_ready(cid):
    for _ in range(60):
        try:
            # PID 1 must have completed the image's temporary bootstrap server.
            if docker("exec", cid, "head", "-n1", DATA + "/postmaster.pid", capture=True) == "1":
                query(cid, "SELECT 1")
                return
        except DrillError:
            pass
        time.sleep(1)
    raise DrillError("Recovery database failed to initialize")


def initialize_auth(cid):
    # This short-lived migrator shares loopback only during bootstrap.
    docker("run", "--rm", "--pull=never", "--network=container:" + cid, "--cap-drop=ALL",
           "--security-opt=no-new-privileges", "-e", "GOTRUE_DB_DRIVER=postgres",
           "-e", "GOTRUE_DB_DATABASE_URL=postgres://supabase_auth_admin:postgres@127.0.0.1:5432/postgres",
           "-e", "API_EXTERNAL_URL=http://localhost", "-e", "GOTRUE_SITE_URL=http://localhost",
           "-e", "GOTRUE_JWT_SECRET=disposable-local-fixture-only-signing-secret",
           AUTH, "auth", "migrate")


def provision(path):
    receipt_path = external(path)
    project = "moneyflow-recovery-" + secrets.token_hex(6)
    name = "supabase_db_" + project
    nonce = secrets.token_hex(32)
    label = LABEL + "=" + nonce
    # Random name plus a unique label: never adopt or remove a pre-existing volume.
    with receipt_path.open("x", encoding="utf-8") as out:
        cid = None
        own_volume = False
        try:
            docker("volume", "create", "--label", label, name)
            labels, = inspect("volume", name, ["Labels"])
            if (labels or {}).get(LABEL) != nonce:
                raise DrillError("Volume identity collision")
            own_volume = True
            cid = docker("create", "--pull=never", "--name", name, "--label", label, "--label",
                         "com.supabase.cli.project=" + project, "--network=none", "--ipc=private",
                         "--user", "postgres", "--cap-drop=ALL", "--security-opt=no-new-privileges",
                         "--mount", "type=volume,src=" + name + ",dst=" + DATA,
                         "-e", "POSTGRES_PASSWORD=postgres", IMAGE, capture=True)
            docker("start", cid)
            wait_ready(cid)
            initialize_auth(cid)
            query(cid, "ALTER SYSTEM SET listen_addresses = ''", user="supabase_admin")
            docker("restart", cid)
            wait_ready(cid)
            query(cid, "SELECT 1 FROM auth.users, auth.identities LIMIT 0")
            query(cid, Path(__file__).with_name("recovery_defaults.sql").read_text(encoding="utf-8-sig"))
            record = dict(project=project, container=cid, nonce=nonce, cluster=cluster(cid), baseline=baseline(cid))
            verify_target(project, cid, record)
            json.dump(record, out)
            out.flush()
            return record
        except BaseException:
            if cid:
                docker("rm", "-fv", cid)
            if own_volume:
                docker("volume", "rm", name)
            raise


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--receipt", required=True)
    try:
        receipt = provision(parser.parse_args().receipt)
        print("Disposable project:", receipt["project"], "\nReview and approve container:", receipt["container"])
    except (DrillError, OSError) as exc:
        sys.exit(str(exc))
