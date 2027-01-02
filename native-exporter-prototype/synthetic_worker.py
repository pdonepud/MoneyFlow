"""Fixed test double: validates inputs and returns an acknowledgement only."""
import hashlib
import json
import os
from pathlib import Path
import sys


def canonical(obj):
    return json.dumps(obj, sort_keys=True, separators=(",", ":")).encode("utf-8")


def main():
    # This worker imports no database or network modules and calls no tools.
    if any(key.upper() not in {"SYSTEMROOT", "LC_ALL"} for key in os.environ):
        return 1
    if "LC_ALL" in os.environ and os.environ["LC_ALL"] != "C":
        return 1
    raw = sys.stdin.buffer.read(65537)
    if len(raw) > 65536:
        return 1
    req = json.loads(raw)
    if set(req) != {"kind", "script", "env"}:
        return 1
    root = Path(__file__).resolve().parent
    records = json.loads((root / "reviewed-options.json").read_text(encoding="utf-8"))
    record = records[req["kind"]]
    endpoint = {"PGHOST": "127.0.0.1", "PGPORT": "55432", "PGUSER": "postgres",
                "PGDATABASE": "postgres", "PGSSLMODE": "verify-full"}
    if req["env"] != {**endpoint, **record["options"]}:
        return 1
    digest = hashlib.sha256(req["script"].encode()).hexdigest()
    if digest != record["script_sha256"]:
        return 1
    print(json.dumps({"kind": req["kind"], "request_sha256": hashlib.sha256(canonical(req)).hexdigest(),
                      "script_sha256": digest, "synthetic_only": True}))
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (KeyError, ValueError, TypeError, OSError):
        sys.exit(1)
