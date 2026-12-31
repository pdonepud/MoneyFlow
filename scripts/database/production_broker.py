"""Framed Unix-socket protocol for the export shim and its single-job Docker broker."""
import json
import hashlib
import os
from pathlib import Path
import re
import socket
import struct
import subprocess
import sys

import production_docker as docker


MAX_REQUEST = 64 * 1024
MAX_PASSWORD = 32768
BLOCK = 64 * 1024
OK = b"OK"
DONE = b"DONE"
SOCKET = "/run/moneyflow/dump.sock"
# rootCaBundle() in Supabase CLI ac6b3b6b68d76e1a70d5f9b0073fea7524b80374.
CLI_CA_SHA = "50a69ecbd3fe8efbb341d1148db9d672be0ce0397be679bf9c9b19de5fcdb139"


def authorize_source(project, env):
    if not re.fullmatch(r"[a-z]{20}", project):
        raise ValueError("Invalid source binding")
    host, user = env["PGHOST"], env["PGUSER"]
    direct = host == f"db.{project}.supabase.co" and user in ("postgres", "cli_login_postgres")
    pool = (re.fullmatch(r"[a-z0-9-]+(?:\.[a-z0-9-]+)*\.pooler\.supabase\.com", host)
            and user in (f"postgres.{project}", f"cli_login_postgres.{project}"))
    if not (direct or pool) or env["PGPORT"] != "5432" or env["PGDATABASE"] != "postgres":
        raise ValueError("Unexpected database destination")
    verify_tls(env, CLI_CA_SHA)


def verify_tls(env, ca_sha):
    roots = ("/tmp/supabase-root.crt",) if "PGSSLROOTCERT_PEM" in env else (
        "system", "/etc/ssl/certs/ca-certificates.crt")
    if env.get("PGSSLROOTCERT", "system") not in roots or env.get("PGSSLMODE") != "verify-full":
        raise ValueError("Invalid TLS destination or trust roots")
    if "PGSSLROOTCERT_PEM" in env and hashlib.sha256(
            env["PGSSLROOTCERT_PEM"].encode()).hexdigest() != ca_sha:
        raise ValueError("Unexpected database root certificates")
    if "PGCONNECT_TIMEOUT" in env and not re.fullmatch(r"[1-9][0-9]?", env["PGCONNECT_TIMEOUT"]):
        raise ValueError("Invalid connect timeout")


def read_exact(sock, size):
    data = bytearray()
    while len(data) < size:
        block = sock.recv(size - len(data))
        if not block:
            raise ValueError("Truncated broker frame")
        data.extend(block)
    return bytes(data)


def receive(sock, limit):
    size = struct.unpack("!I", read_exact(sock, 4))[0]
    if size > limit:
        raise ValueError("Oversized broker frame")
    return read_exact(sock, size)


def send(sock, data):
    sock.sendall(struct.pack("!I", len(data)) + data)


def unique(pairs):
    values = dict(pairs)
    if len(values) != len(pairs):
        raise ValueError("Duplicate broker field")
    return values


def request(sock, args, environ, output):
    # The public request carries only the CLI's allowlisted dump options. In
    # particular HOME, daemon selection and credentials never enter its JSON.
    env = {key: environ[key] for key in docker.DUMP_ENV - {"PGPASSWORD"} if key in environ}
    payload = json.dumps({"args": args, "env": env}).encode()
    if len(payload) > MAX_REQUEST:
        raise ValueError("Oversized dump request")
    send(sock, payload)
    if receive(sock, len(OK)) != OK:
        raise ValueError("Broker rejected request")
    if args[:1] == ["run"]:
        password = environ["PGPASSWORD"].encode()
        if not 0 < len(password) <= MAX_PASSWORD or any(c in password for c in (b"\n", b"\r", b"\0")):
            raise ValueError("Invalid dump password")
        send(sock, password)
    while block := receive(sock, BLOCK):
        output.write(block)
    if receive(sock, len(DONE)) != DONE:
        raise ValueError("Incomplete dump")


def command(raw, label, authorize):
    msg = json.loads(raw, object_pairs_hook=unique)
    if type(msg) is not dict or set(msg) != {"args", "env"}:
        raise ValueError("Invalid request")
    args, env = msg["args"], msg["env"]
    if (type(args) is not list or not all(type(a) is str for a in args)
            or type(env) is not dict or not set(env) <= docker.DUMP_ENV - {"PGPASSWORD"}
            or not all(type(v) is str and "\0" not in v for v in env.values())):
        raise ValueError("Invalid dump parameters")
    argv, child = docker.invocation(args, label, dict(env, HOME="/nonexistent"))
    if argv[0] == "run":
        authorize(child)
    return argv, child


def serve_one(sock, label, authorize, expected_uid, executable, expected_dump=None):
    # The listener is mounted only in this export namespace. Linux reports
    # peer credentials independently of all fields supplied by the shim.
    _, uid, _ = struct.unpack("3i", sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
    if uid != expected_uid:
        raise ValueError("Unexpected broker peer")
    argv, env = command(receive(sock, MAX_REQUEST), label, authorize)
    mode = None
    if argv[0] == "run":
        mode = "role" if "RESERVED_ROLES" in env else "data" if "INCLUDED_SCHEMAS" in env else "schema"
        if expected_dump is not None and mode != expected_dump:
            raise ValueError("Unexpected dump order")
    send(sock, OK)
    password = b""
    if argv[0] == "run":
        password = receive(sock, MAX_PASSWORD)
        if not password or any(c in password for c in (b"\n", b"\r", b"\0")):
            raise ValueError("Invalid password frame")
    with subprocess.Popen([executable, *argv], env=env, stdin=subprocess.PIPE,
                          stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, close_fds=True) as proc:
        try:
            if password:
                proc.stdin.write(password + b"\n")
            proc.stdin.close()
            while block := proc.stdout.read1(BLOCK):
                send(sock, block)
            if proc.wait() != 0:
                raise ValueError("Dump command failed")
            send(sock, b"")
            send(sock, DONE)
        finally:
            if proc.poll() is None:
                proc.kill()
    return mode


def shim(args):
    docker.invocation(args, "preflight", os.environ)
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        sock.settimeout(180)
        sock.connect(SOCKET)
        request(sock, args, os.environ, sys.stdout.buffer)
    if args[:1] == ["run"]:
        for variable, name in (("RESERVED_ROLES", "roles"), ("INCLUDED_SCHEMAS", "data"),
                               ("EXCLUDED_SCHEMAS", "schema")):
            if variable in os.environ:
                (Path(os.environ["HOME"]) / (name + ".helper")).touch(mode=0o600, exist_ok=False)
                break


def listen(label, authorize, uid):
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
        listener.bind(SOCKET)
        os.chmod(SOCKET, 0o600)
        listener.listen(1)
        # A normal exit certifies successful completion of all three dump responses.
        dumps = iter(("role", "schema", "data"))
        expected = next(dumps)
        for _ in range(16):
            conn, _ = listener.accept()
            with conn:
                conn.settimeout(180)
                mode = serve_one(conn, label, authorize, uid, "/broker/docker", expected)
                if mode is not None:
                    expected = next(dumps, None)
                    if expected is None:
                        return
        raise ValueError("Incomplete dump sequence")
