"""Read-only post-run audit. Use an operator terminal for the optional disposable canary."""
import argparse
import base64
import getpass
import io
import json
import re
import subprocess
import warnings
from urllib.parse import urlencode
import zipfile

REPO = "repos/pdonepud/MoneyFlow"
WORKFLOW = ".github/workflows/synthetic-database-recovery.yml"


def read_api(endpoint):
    result = subprocess.run(["gh", "api", REPO+endpoint], capture_output=True)
    if result.returncode:
        raise ValueError("GitHub evidence unavailable")
    return result.stdout


def scan(archive, values, observation=None):
    # Match full private-key records and common encoded headers, including output
    # with timestamps/prefixes. Keep evidence in memory and report no matched bytes.
    needles = [b"-----BEGIN "+b"OPENSSH PRIVATE KEY", b"AGE-SECRET-"+b"KEY-",
               b"b3BlbnNzaC1rZXktdjE", b"LS0tLS1CRUdJTiBPUEVOU1NIIFBSSVZBVEUgS0VZ"]
    for value in values:
        needles.extend((value, base64.b64encode(value), value.hex().encode()))
    with zipfile.ZipFile(io.BytesIO(archive)) as logs:
        files = [f for f in logs.infolist() if not f.is_dir()]
        if not files or sum(f.file_size for f in files) > 64 << 20:
            raise ValueError("Missing or oversized log archive")
        observed = False
        for f in files:
            data = logs.read(f)
            if observation and re.search(observation, data):
                observed = True
            if any(n in data for n in needles):
                raise ValueError("Sensitive marker in run logs")
        if observation and not observed:
            raise ValueError("Missing independent ref observation")
        return len(files)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("run", type=int)
    p.add_argument("attempt", type=int)
    p.add_argument("sha", help="expected run head SHA")
    p.add_argument("ref", help="exact ref, e.g. refs/pull/123/merge")
    p.add_argument("--gate", action="store_true", help="also scan for the disposable environment secret")
    a = p.parse_args()
    if not re.fullmatch(r"[0-9a-f]{40}", a.sha) or not a.ref.startswith("refs/"):
        p.error("Supply the verified run SHA and full ref")
    endpoint = f"/actions/runs/{a.run}"
    attempt = endpoint+f"/attempts/{a.attempt}"
    meta = json.loads(read_api(attempt))
    if (meta["status"] != "completed" or meta["head_sha"] != a.sha or meta["path"] != WORKFLOW
            or meta["run_attempt"] != a.attempt or meta["id"] != a.run):
        raise ValueError("Run identity or status mismatch")
    prefix = f"mfstageD-{a.run}-{a.attempt}-".encode()
    values = [prefix+s for s in (b"writer", b"writekey", b"reader", b"readkey", b"token", b"db")]
    observation = None
    if a.gate:
        import sys
        if not sys.stdin.isatty():
            raise ValueError("Gate audit needs a private operator terminal")
        with warnings.catch_warnings():
            warnings.simplefilter("error", getpass.GetPassWarning)
            value = getpass.getpass("Disposable Stage D canary only: ").encode()
        if len(value) < 32:
            raise ValueError("Missing disposable canary")
        values.append(value)
        ref_type = "tag" if a.ref.startswith("refs/tags/") else "branch"
        fields = f"event={meta['event']} ref={a.ref} type={ref_type} sha=".encode()
        # For a PR the observer runs on the test merge SHA; the run API reports the head SHA.
        observation = re.escape(fields) + (rb"[0-9a-f]{40}" if meta["event"] == "pull_request" else a.sha.encode())
    elif (meta["event"] != "workflow_dispatch" or a.ref != "refs/heads/feature/disposable-production-backup-acceptance"
          or a.ref != "refs/heads/"+meta["head_branch"]):
        raise ValueError("Unexpected runtime ref")
    count = scan(read_api(attempt+"/logs"), values, observation)
    artifacts = json.loads(read_api(endpoint+"/artifacts"))
    caches = json.loads(read_api("/actions/caches?"+urlencode({"ref": a.ref})))
    if artifacts["total_count"] or caches["total_count"]:
        raise ValueError("Unexpected artifact or cache; pause for private inspection")
    print(f"Audited {count} log entries, zero artifacts and zero caches on the specified ref")


if __name__ == "__main__":
    try:
        main()
    except (ValueError, OSError, zipfile.BadZipFile) as exc:
        raise SystemExit("Evidence audit failed: "+type(exc).__name__) from None
