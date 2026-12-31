"""Test-only entry point, never selected by the production workflow."""
import json
import os
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from production_namespace import isolated


if __name__ == "__main__":
    root = Path(sys.argv[1])
    fixture = root / "fixture/public.json"
    # Private network namespace for both the producer and broker. Only the
    # separate dump container uses host networking for the loopback TLS source.
    os.unshare(os.CLONE_NEWNET)
    if os.readlink("/proc/self/ns/net") == (root / "control/host-net").read_text().strip():
        raise SystemExit("Synthetic network isolation failed")
    isolated(root, sys.argv[2], worker="/opt/moneyflow/scripts/database/acceptance_worker.py",
             policy_sha=json.loads(fixture.read_text())["policy_sha"], public_fixture=fixture,
             store_socket=root / "store.sock" if sys.argv[2] == "upload" else None)
