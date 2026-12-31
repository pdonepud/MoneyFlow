"""Read-only test stand-in selected by the actual CLI, installed only in its probe PATH."""
import hashlib
import os
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import production_docker as docker

argv, env = docker.invocation(sys.argv[1:], "probe", os.environ)
if argv[:2] == ["image", "inspect"]:
    print("[]")
else:
    if (argv[argv.index("--network") + 1] != "host" or env["PGDATABASE"] != "postgres"
            or env["PGHOST"] not in ("127.0.0.1", "host.docker.internal")):
        raise ValueError("Unexpected dump route")
    script = sys.argv[-2].removeprefix(docker.INLINE_CA)
    options = docker.DUMP_OPTIONS[hashlib.sha256(script.encode()).hexdigest()]
    mode = "role" if "RESERVED_ROLES" in options else "data" if "INCLUDED_SCHEMAS" in options else "schema"
    with (Path(os.environ["HOME"]) / ("observed-" + mode)).open("xb") as proof:
        proof.write(b"docker host")
