#!/usr/bin/python3 -I
"""The Supabase CLI may only inspect or run the reviewed PostgreSQL dump image."""
import os
from pathlib import Path
import subprocess
import sys

IMAGE = "public.ecr.aws/supabase/postgres"
TAG = IMAGE + ":17.12.0.002"
DIGEST = IMAGE + "@sha256:0b64586fb84124b9070525a6528616594a1aa84a75d84cd4c3d43acc8de3ba92"
DUMP_ENV = set("""PGHOST PGPORT PGUSER PGPASSWORD PGDATABASE PGCONNECT_TIMEOUT PGSSLMODE
PGSSLROOTCERT PGSSLROOTCERT_PEM EXTRA_FLAGS EXTRA_SED INCLUDED_SCHEMAS EXCLUDED_SCHEMAS
RESERVED_ROLES ALLOWED_CONFIGS""".split())


def invocation(args, label, environ):
    env = {"PATH": "/usr/bin:/bin", "HOME": environ["HOME"]}
    if args == ["image", "inspect", TAG]:
        return ["image", "inspect", DIGEST], env
    if args[:2] != ["run", "--rm"]:
        raise ValueError
    flags = ["run", "--rm", "-i", "--pull=never", "--log-driver=none", "--read-only",
             "--tmpfs", "/tmp:rw,nosuid,nodev,size=64m", "--label", "moneyflow.backup=" + label]
    i = 2
    while i < len(args) and args[i] != TAG:
        flag, value = args[i:i+2]
        if (flag, value) == ("-e", "PGPASSWORD"):
            i += 2
            continue
        if flag == "-e" and value in DUMP_ENV:
            env[value] = environ[value]
        elif flag == "--network" and value in ("host", "bridge"):
            pass
        elif flag == "--add-host" and value == "host.docker.internal:host-gateway":
            pass
        else:
            raise ValueError
        flags.extend([flag, value])
        i += 2
    if args[i+1:i+3] != ["bash", "-c"] or len(args[i+1:]) != 4 or args[-1] != "--":
        raise ValueError
    if env.get("PGSSLMODE") != "verify-full":
        if "PGSSLMODE" not in env:
            flags.extend(["-e", "PGSSLMODE"])
        env["PGSSLMODE"] = "verify-full"
    if "PGSSLROOTCERT" not in env:
        env["PGSSLROOTCERT"] = "system"
        flags.extend(["-e", "PGSSLROOTCERT"])
    # Docker persists -e values in container metadata. Feed the password to the
    # trusted dump shell through stdin; only the fixed prelude appears in argv.
    script = 'IFS= read -r PGPASSWORD || exit 1\nexport PGPASSWORD\n' + args[-2]
    return [*flags, DIGEST, "bash", "-c", script, "--"], env


if __name__ == "__main__":
    try:
        argv, child = invocation(sys.argv[1:], Path(__file__).resolve().parents[1].name, os.environ)
        if argv[0] == "run":
            if "RESERVED_ROLES" in child:
                marker = "roles.helper"
            elif "INCLUDED_SCHEMAS" in child:
                marker = "data.helper"
            elif "EXCLUDED_SCHEMAS" in child:
                marker = "schema.helper"
            else:
                raise ValueError
            (Path(child["HOME"]) / marker).touch(mode=0o600)
            password = os.environ.pop("PGPASSWORD")
            if not password or "\n" in password or "\r" in password:
                raise ValueError
            proc = subprocess.run(["/usr/bin/docker", *argv], env=child, input=(password+"\n").encode())
            sys.exit(0 if proc.returncode == 0 else 1)
        os.execve("/usr/bin/docker", ["docker", *argv], child)
    except (KeyError, ValueError, OSError):
        sys.exit("Unsupported production dump helper invocation")
