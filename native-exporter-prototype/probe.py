"""Secretless experiment for a Docker-free MoneyFlow export adapter.

This module deliberately cannot run PostgreSQL, Bash, Docker, or a network
request. It verifies the reviewed dump recipes, then sends each to a fixed
Python test double over stdin. No real dump, encryption, or recovery is claimed.
"""
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys


ROOT = Path(__file__).resolve().parent
ORDER = ("role", "schema", "data")
HASHES = {
    "role": "37a5b66b5edc390c44804e1eb4a0bc8e26cf2fdaad81becb81059c3a94a04e81",
    "schema": "5cd57189f6565ddf651ff149995398a4c9b1971ca34a0093a77c011a41f21d64",
    "data": "c943c7a926122ea0649ddd4bf9b8fb9b12bed23ac9f33da0b489ac83e687d241",
}
OPTIONS_SHA = "570fe24c0588305cb9f946a20cd4bf939d5017495735f367d0338a9482409b6d"
ENDPOINT = {"PGHOST": "127.0.0.1", "PGPORT": "55432", "PGUSER": "postgres",
            "PGDATABASE": "postgres", "PGSSLMODE": "verify-full"}
MAX_RESPONSE = 4096  # The trusted test double returns only a tiny witness.


class ProbeError(Exception):
    pass


def canonical(obj):
    return json.dumps(obj, sort_keys=True, separators=(",", ":")).encode("utf-8")


def sha(data):
    return hashlib.sha256(data).hexdigest()


@dataclass(frozen=True)
class Plan:
    kind: str
    script: str
    env: tuple[tuple[str, str], ...]

    def request(self):
        return {"kind": self.kind, "script": self.script, "env": dict(self.env)}


def build_plans(fixture_path=ROOT / "supabase-3.4.0-dump.json",
                options_path=ROOT / "reviewed-options.json"):
    """Compile exactly the reviewed script bytes and the fixed synthetic target."""
    scripts = json.loads(fixture_path.read_text(encoding="utf-8"))["scripts"]
    options = json.loads(options_path.read_text(encoding="utf-8"))
    if set(scripts) != set(ORDER) or set(options) != set(ORDER):
        raise ProbeError("Unexpected export modes")
    if sha(canonical(options)) != OPTIONS_SHA:
        raise ProbeError("Unreviewed option manifest")
    plans = []
    for kind in ORDER:
        script = scripts[kind]
        record = options[kind]
        if sha(script.encode("utf-8")) != HASHES[kind] or record["script_sha256"] != HASHES[kind]:
            raise ProbeError("Unreviewed dump script")
        if set(record["options"]) & set(ENDPOINT):
            raise ProbeError("Option attempted to change connection")
        env = {**ENDPOINT, **record["options"]}
        plans.append(Plan(kind, script, tuple(sorted(env.items()))))
    return tuple(plans)


def child_env():
    # No PATH, database password, Supabase access token, R2 credential, or
    # injected Python settings. Windows may need SystemRoot for process startup.
    if os.name == "nt":
        return {"SystemRoot": os.environ["SystemRoot"]} if "SystemRoot" in os.environ else {}
    return {"LC_ALL": "C"}


def invoke_double(plan):
    """Execute only the fixed, local Python stdlib test double, never SQL tools."""
    proc = subprocess.run(
        [sys.executable, "-IB", str(ROOT / "synthetic_worker.py")],
        input=canonical(plan.request()), stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        env=child_env(), cwd=ROOT, timeout=5, check=False,
    )
    if proc.returncode or len(proc.stdout) > MAX_RESPONSE:
        raise ProbeError("Synthetic worker rejected the request")
    return proc.stdout


def run_probe(execute=invoke_double):
    """Return a receipt only after all three matching witnesses are received."""
    receipts = []
    for plan in build_plans():
        try:
            raw = execute(plan)
            if not isinstance(raw, bytes) or len(raw) > MAX_RESPONSE:
                raise ProbeError("Invalid witness size")
            witness = json.loads(raw)
            expected = {"kind": plan.kind, "request_sha256": sha(canonical(plan.request())),
                        "script_sha256": HASHES[plan.kind], "synthetic_only": True}
            if witness != expected:
                raise ProbeError("Incorrect witness")
        except (ValueError, OSError, subprocess.SubprocessError) as exc:
            raise ProbeError("Synthetic probe failed") from exc
        receipts.append(witness)
    return {"status": "synthetic-only", "witnesses": receipts, "live_postgres": "not-run",
            "production_qualified": False}


if __name__ == "__main__":
    print(json.dumps(run_probe(), indent=2))
