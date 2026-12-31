"""Trusted disposable controller. Only public fixture metadata is mounted into the worker."""
import base64
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import shlex
import socket
import struct
import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import patch
import uuid

HERE = Path(__file__).resolve().parent
DB = HERE.parent
sys.path.insert(0, str(DB))
import recover
import provenance
import r2_backup
sys.path.insert(0, str(HERE))
from store import Store
import recovery_target as target


def require(condition):
    if not condition:
        raise RuntimeError("Synthetic fixture verification failed")


def run(args, *, data=None, env=None):
    return subprocess.run(args, input=data or b"", stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                          env=env, check=True, timeout=900).stdout


def password_for(cid, role):
    require(role in ("postgres", "supabase_auth_admin"))
    password = secrets.token_hex(32)
    # psql's password command constructs the verifier client-side. Neither
    # the command string nor the server's SQL contains the cleartext password.
    run(["/usr/bin/docker", "exec", "-i", "--user", "postgres", cid, "psql", "-Xqw",
         "-h", target.SOCKET, "-U", "supabase_admin", "-d", "postgres", "-v", "ON_ERROR_STOP=1", "-c",
         "\\password " + role], data=((password + "\n") * 2).encode())
    return password


def image_command(image, *args):
    entry, default = target.inspect("image", image, ["Config.Entrypoint", "Config.Cmd"])
    command = [*(entry or []), *(args or default or [])]
    require(command and all(type(arg) is str and arg for arg in command))
    return command


def initialize_auth(cid):
    password = password_for(cid, "supabase_auth_admin")
    frames = f"postgres://supabase_auth_admin:{password}@127.0.0.1:5432/postgres\n{secrets.token_hex(32)}\n"
    wrapper = ('IFS= read -r GOTRUE_DB_DATABASE_URL; IFS= read -r GOTRUE_JWT_SECRET; '
               'export GOTRUE_DB_DATABASE_URL GOTRUE_JWT_SECRET; exec "$@"')
    # The migration shares only the synthetic DB network. Do not place the
    # DB URL, JWT value or a password in create/exec metadata or container logs.
    reader, writer = os.pipe()
    with os.fdopen(reader, "rb") as pipe:
        with os.fdopen(writer, "wb") as output:
            output.write(frames.encode())
        target.docker("run", "--rm", "-i", "--pull=never", "--network=container:"+cid,
                      "--cap-drop=ALL", "--security-opt=no-new-privileges", "--log-driver=none",
                      "-e", "GOTRUE_DB_DRIVER=postgres", "-e", "API_EXTERNAL_URL=http://localhost",
                      "-e", "GOTRUE_SITE_URL=http://localhost", "--entrypoint", "/bin/sh",
                      target.AUTH, "-ceu", wrapper, "--", *image_command(target.AUTH, "auth", "migrate"),
                      stdin=pipe)


def launch(root, name, values):
    output = run(["/bin/bash", "-p", "-c", 'source "$1"; run_phase "$2" "$3"', "acceptance",
         DB / "production_phase.sh", name, HERE / "namespace.py"], env={
             "PATH": "/usr/bin:/bin", "MF_ROOT": str(root), "RUNNER_TEMP": str(root.parent), **values})
    print(f"Verified synthetic {name} phase", flush=True)
    return output.decode("ascii")


def signer_witness(root):
    work = root / "fixture"
    run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", work / "witness"])
    run([root / "tools/age-keygen", "-o", work / "identity"])
    pub = " ".join((work / "witness.pub").read_text().split()[:2])
    policy = provenance.canonical(dict(source="supabase:" + "a"*20, producer_key=pub,
        recipient=run([root / "tools/age-keygen", "-y", work / "identity"]).decode().strip()))
    cfg = dict(decoys="/host-only-bin", policy_sha=hashlib.sha256(policy).hexdigest(),
               signer_fp=run(["ssh-keygen", "-lf", work / "witness.pub"]).decode().split()[1])
    public = work / "public.json"
    public.write_text(json.dumps(cfg))
    public.chmod(0o444)
    handoff = dict(MF_POLICY_B64=base64.b64encode(policy).decode())
    launch(root, "policy", handoff)
    handoff["MF_SIGNER_B64"] = base64.b64encode((work / "witness").read_bytes()).decode()
    launch(root, "signer", handoff)
    (work / "witness").unlink()
    require(run(["sudo", "-n", "stat", "-c", "%u:%a", root / "vault/producer"]).strip() == b"61032:600")
    print("Verified disposable signing key in dedicated signer vault", flush=True)


def controller(root):
    work = root / "fixture"
    require(os.path.ismount(work) and work.stat().st_mode & 0o077 == 0)
    os.environ.clear()
    os.environ.update(PATH="/usr/bin:/bin", HOME=str(work), TMPDIR=str(work),
                      MONEYFLOW_AGE_BIN=str(root / "tools/age"))
    label = "moneyflow.fixture=" + root.name
    require(run(["findmnt", "-no", "FSTYPE", "--mountpoint", work]).strip() == b"tmpfs")
    require("noswap" in run(["findmnt", "-no", "OPTIONS", "--mountpoint", work]).decode().strip().split(","))
    run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", work / "signer"])
    run([root / "tools/age-keygen", "-o", work / "identity"])
    pub = (work / "signer.pub").read_text().split()[:2]
    policy = dict(source="supabase:" + "a"*20, producer_key=" ".join(pub),
                  recipient=run([root / "tools/age-keygen", "-y", work / "identity"]).decode().strip())
    policy_bytes = json.dumps(policy, sort_keys=True).encode()
    (work / "policy.json").write_bytes(policy_bytes)
    fixtures = {name: secrets.token_hex(32) for name in
                ("SUPABASE_ACCESS_TOKEN", "SUPABASE_DB_PASSWORD", "MF_WRITER_ID", "MF_WRITER_SECRET",
                 "MF_READER_ID", "MF_READER_SECRET")}
    def pair_digest(role):
        pair = [fixtures["MF_"+role+"_"+field] for field in ("ID", "SECRET")]
        return hashlib.sha256("\0".join(pair).encode()).hexdigest()
    run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
         "-subj", "/CN=127.0.0.1", "-addext", "subjectAltName=IP:127.0.0.1",
         "-keyout", work / "server.key", "-out", work / "server.crt"])
    # Use a dedicated loopback TLS source. The controller generates export
    # credentials only after the database and Auth baseline have initialized.
    pg_uid = target.docker("run", "--rm", "--pull=never", "--network=none", "--label", label,
                           "--cap-drop=ALL", "--log-driver=none", "--entrypoint", "id",
                           target.IMAGE, "-u", "postgres", capture=True)
    require(pg_uid.isdecimal() and 0 < int(pg_uid) < 65535)
    tls = work / "tls"
    tls.mkdir(mode=0o700)
    for name in ("server.key", "server.crt"):
        run(["sudo", "-n", "install", "-o", pg_uid, "-m", "0600", work/name, tls/name])
    run(["sudo", "-n", "chown", pg_uid, tls])
    original_cmd, = target.inspect("image", target.IMAGE, ["Config.Cmd"])
    require(isinstance(original_cmd, list) and original_cmd and original_cmd[0] == "postgres"
            and all(isinstance(arg, str) for arg in original_cmd))
    cid = target.docker("run", "-d", "--pull=never", "--label", label, "--log-driver=none",
                        "--memory=1g", "--memory-swap=1g", "--cpus=2", "--pids-limit=256",
                        "--tmpfs", f"{target.DATA}:rw,nodev,nosuid,noexec,size=512m,mode=0700,uid={pg_uid}",
                        "--mount", f"type=bind,src={tls},dst=/fixture-tls,readonly",
                        "-p", "127.0.0.1::5432",
                        target.IMAGE, *original_cmd, "-c", "ssl=on",
                        "-c", "ssl_cert_file=/fixture-tls/server.crt",
                        "-c", "ssl_key_file=/fixture-tls/server.key", capture=True)
    require(re.fullmatch("[a-f0-9]{64}", cid))
    target.wait_ready(cid)
    target.initialize_auth(cid)
    fixtures["SUPABASE_DB_PASSWORD"] = password_for(cid, "postgres")
    ports, = target.inspect("container", cid, ["NetworkSettings.Ports"])
    binding, = ports["5432/tcp"]
    require(binding["HostIp"] == "127.0.0.1")
    for migration in sorted((DB.parents[1] / "supabase/migrations").glob("*.sql")):
        target.query(cid, migration.read_text(encoding="utf-8-sig"))
    uid = str(uuid.uuid4())
    target.query(cid, f"INSERT INTO auth.users(id) VALUES ('{uid}'); "
                 f"INSERT INTO public.paychecks(user_id, received_on, amount_cents) VALUES ('{uid}',CURRENT_DATE,123)")
    contract = (DB / "verify_permissions.sql").read_text()
    catalog = (DB / "catalog.sql").read_text()
    require(target.query(cid, contract) == "t")
    parity = target.query(cid, catalog)
    require(re.fullmatch("[0-9a-f]{64}", parity))
    decoys = root / "host-only-bin"
    decoys.mkdir(mode=0o700)
    for name in ("docker", "podman"):
        tool = decoys / name
        tool.write_text("#!/bin/sh\nprintf invoked > " + shlex.quote(str(decoys/"invoked")) + "\n")
        tool.chmod(0o755)
    public = dict(decoys=str(decoys), policy_sha=hashlib.sha256(policy_bytes).hexdigest(), writer=pair_digest("WRITER"),
                  reader=pair_digest("READER"), ca=(work / "server.crt").read_text(),
                  port=binding["HostPort"], signer_fp=run(["ssh-keygen", "-lf", work / "signer.pub"]).decode().split()[1])
    public_file = work / "public.json"
    public_file.write_text(json.dumps(public))
    public_file.chmod(0o444)
    launch(root, "policy", {"MF_POLICY_B64": base64.b64encode(policy_bytes).decode()})
    launch(root, "signer", {"MF_POLICY_B64": base64.b64encode(policy_bytes).decode(), "MF_SIGNER_B64": base64.b64encode((work / "signer").read_bytes()).decode()})
    (work / "signer").unlink()
    query_path = root / "query.sock"
    def queries(server):
        for token, sql in ((b"C", catalog), (b"P", contract), (b"C", catalog)):
            conn, _ = server.accept()
            with conn:
                conn.settimeout(20)
                _, peer, _ = struct.unpack("3i", conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
                require(peer == 61031 and conn.recv(1) == token)
                result = target.query(cid, sql)
                require(result == (parity if token == b"C" else "t"))
                conn.sendall(result.encode("ascii"))
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as server:
        server.bind(str(query_path))
        query_path.chmod(0o600)
        run(["sudo", "-n", "ln", query_path, root / "ipc/query.sock"])
        run(["sudo", "-n", "chown", "61031", query_path])
        server.listen(1)
        server.settimeout(120)
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(queries, server)
            launch(root, "export", {k: fixtures[k] for k in ("SUPABASE_ACCESS_TOKEN", "SUPABASE_DB_PASSWORD")})
            future.result(timeout=30)
    require(target.query(cid, catalog) == parity and target.query(cid, contract) == "t")
    signed = launch(root, "sign", {})
    match = re.fullmatch(r"SIGNED ([0-9a-f]{64})\nVerified isolated sign phase\n", signed)
    require(match)
    checksum = match[1]
    reader_pair = (fixtures["MF_READER_ID"], fixtures["MF_READER_SECRET"])
    objects = Store((fixtures["MF_WRITER_ID"], fixtures["MF_WRITER_SECRET"]), reader_pair)
    endpoint = root / "store.sock"
    with socket.socket(socket.AF_UNIX) as server:
        server.bind(str(endpoint))
        endpoint.chmod(0o600)
        run(["sudo", "-n", "chown", "61031", endpoint])
        server.listen(1)
        server.settimeout(120)
        with ThreadPoolExecutor(max_workers=1) as pool:
            store_worker = pool.submit(objects.serve_upload, server)
            publication = launch(root, "upload", dict(MF_R2_ACCOUNT="0"*32,
                                **{k:v for k,v in fixtures.items() if k.startswith("MF_")}))
            store_worker.result(timeout=30)
    match = re.fullmatch(r"Verified backup (completed/[0-9a-f]{32}) ([0-9a-f]{64})\nVerified isolated upload phase\n", publication)
    require(match and match[2] == checksum and not (decoys / "invoked").exists())
    base = match[1]
    blob, record = base+r2_backup.ARCHIVE, base+r2_backup.RECORD
    require(objects.events == [("put", blob), ("get", blob), ("put", record)])
    archive_dir = work / "download"
    archive_dir.mkdir(mode=0o700)
    archive = archive_dir / "backup.age"
    independent_policy = provenance.policy_at(work / "policy.json", archive)
    r2_backup.transfer(None, objects.reader(reader_pair), base, archive, independent_policy, checksum)
    require(objects.events[-2:] == [("get", record), ("get", blob)])
    receipt = target.provision(work / "receipt.json")
    for container in (cid, receipt["container"]):
        config, args, log_driver = target.inspect("container", container, ["Config", "Args", "HostConfig.LogConfig.Type"])
        metadata = json.dumps([config, args])
        require(log_driver == "none" and all(value not in metadata for value in fixtures.values()))
    recover.recover(SimpleNamespace(backup=archive_dir/"backup.age", identity=work/"identity",
                    sha256=checksum, receipt=work/"receipt.json",
                    policy=work/"policy.json", project=receipt["project"], approve_disposable=receipt["container"]))
    require(target.query(receipt["container"], f"SELECT amount_cents FROM public.paychecks WHERE user_id='{uid}'") == "123")
    print("Verified restored fixture row, catalog, permission contract and committed receipt")


if __name__ == "__main__":
    os.umask(0o077)
    root = Path(sys.argv[1])
    if sys.argv[2:] == ["signer-witness"]:
        signer_witness(root)
        sys.exit(0)
    original = target.docker
    label = "moneyflow.fixture=" + root.name
    def labelled(*args, **kwargs):
        if args[0] in ("create", "run") and label not in args:
            args = (args[0], "--label", label, *args[1:])
        elif args[:2] == ("volume", "create"):
            args = ("volume", "create", "--label", label, *args[2:])
        if args[0] in ("create", "run") and target.IMAGE in args and "--entrypoint" not in args:
            idx = args.index(target.IMAGE)
            flags = list(args[:idx])
            # Strip the historical provisioning fixture's public bootstrap
            # default before the host Docker process is ever started.
            if "POSTGRES_PASSWORD=postgres" in flags:
                i = flags.index("POSTGRES_PASSWORD=postgres")
                require(i > 0 and flags[i-1] == "-e")
                del flags[i-1:i+1]
            wrapper = ('POSTGRES_PASSWORD=$(od -An -N32 -tx1 /dev/urandom | tr -d " [:space:]"); '
                       '[ "${#POSTGRES_PASSWORD}" = 64 ]; export POSTGRES_PASSWORD; exec "$@"')
            if "--log-driver=none" not in flags:
                flags.append("--log-driver=none")
            args = (*flags, "--entrypoint", "/bin/sh", target.IMAGE, "-ceu", wrapper, "--",
                    *image_command(target.IMAGE, *args[idx+1:]))
        return original(*args, **kwargs)
    try:
        with patch.object(target, "docker", labelled), patch.object(target, "initialize_auth", initialize_auth):
            controller(root)
    except Exception:
        sys.exit("Synthetic fixture or isolated acceptance failed")
