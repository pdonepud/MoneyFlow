"""Offline adapter for the hosted control plane. Dump requests go to the real sealed shim."""
import json
import os
import socket
from pathlib import Path
import sys


def main():
    args = sys.argv[1:]
    if args == ["--version"]:
        print("3.4.0")
        return
    if args[:1] != ["db"] or "--remote=" + "a"*20 not in args:
        raise ValueError
    cfg = json.loads(Path("/broker/fixture.json").read_text())
    if args[1] == "query":
        query = Path(args[args.index("--file")+1]).name
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
            sock.settimeout(20)
            sock.connect("/run/moneyflow/query.sock")
            sock.sendall({"catalog.sql": b"C", "verify_permissions.sql": b"P"}[query])
            with sock.makefile("rb") as stream:
                reply = stream.read(65).decode("ascii")
        result = ([{"catalog_sha256": reply}] if query == "catalog.sql"
                  else [{"contract_ok": reply == "t"}])
        print(json.dumps(result))
        return
    if args[1] != "dump":
        raise ValueError
    # The real pinned CLI constructs and resolves every Docker dump command.
    # Only remote project discovery is replaced by the fixture's loopback URL.
    index = args.index("--remote=" + "a"*20)
    args[index:index+1] = ["--db-url", f"postgresql://postgres@127.0.0.1:{cfg['port']}/postgres"]
    cli = Path(sys.executable).parents[2] / "tools/supabase"
    env = {k: os.environ[k] for k in ("HOME", "PATH", "TMPDIR")}
    env["PGPASSWORD"] = os.environ["SUPABASE_DB_PASSWORD"]
    env["SUPABASE_DB_PASSWORD"] = env["PGPASSWORD"]
    os.execve(cli, [str(cli), *args], env)


if __name__ == "__main__":
    main()
