"""Only the disposable authority, control-plane fixture and object store differ in this worker."""
import hashlib
import ctypes
import errno
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
from unittest.mock import patch

sys.path.insert(0, "/opt/moneyflow/scripts/database")
import production_worker as worker
import acceptance_store
import cli_probe
sys.path.remove("/opt/moneyflow/scripts/database")


def main():
    cfg = json.loads(Path("/broker/fixture.json").read_text())
    phase = sys.argv[1]
    prod = worker.backup
    prod.POLICY_SHA, prod.SIGNER_FP = cfg["policy_sha"], cfg["signer_fp"]
    def validate_endpoint(_project, env):
        expected = dict(PGHOST="127.0.0.1", PGPORT=cfg["port"], PGUSER="postgres",
                        PGDATABASE="postgres", PGSSLMODE="verify-full")
        if _project != "a"*20 or any(env.get(k) != v for k, v in expected.items()):
            raise ValueError("Wrong synthetic endpoint")
        worker.broker.verify_tls(env, hashlib.sha256(cfg["ca"].encode()).hexdigest())
    worker.broker.authorize_source = validate_endpoint
    if phase == "broker":
        validate_command = worker.broker.command
        def fixture_tls(raw, label, authorize):
            # First validate the unmodified real CLI request and its destination.
            # The loopback server has a disposable CA. Insert only its public
            # certificate through the same validated inline-CA path as production.
            argv, env = validate_command(raw, label, authorize)
            if argv[0] != "run":
                return argv, env
            if env.get("PGSSLROOTCERT") != "system" or "PGSSLROOTCERT_PEM" in env:
                raise ValueError("Unexpected fixture CLI trust configuration")
            msg = json.loads(raw, object_pairs_hook=worker.broker.unique)
            args = msg["args"]
            index = args.index(worker.broker.docker.TAG)
            args[index:index] = ["-e", "PGSSLROOTCERT_PEM"]
            msg["env"]["PGSSLROOTCERT_PEM"] = cfg["ca"]
            if "PGSSLROOTCERT" in msg["env"]:
                msg["env"]["PGSSLROOTCERT"] = "/tmp/supabase-root.crt"
            args[-2] = worker.broker.docker.INLINE_CA + args[-2]
            return validate_command(json.dumps(msg), label, authorize)
        worker.broker.command = fixture_tls
    original = prod.backup.checked_tool
    def select(name, version, override):
        tool = original(name, version, override)
        if name == "supabase":
            return str(Path(__file__).with_name("fixture-cli"))
        return tool
    prod.backup.checked_tool = select
    def client(account, pair):
        assert account == "0"*32 and acceptance_store.credential(pair) in (cfg["writer"], cfg["reader"])
        return acceptance_store.Client(pair)
    validate = worker.validate
    def validate_with_cli(root, phase):
        validate(root, phase)
        if phase == "export":
            cli_probe.check(root / "tools/supabase", Path(__file__).parent / "probe-bin", root / "ram/scratch")
    original_phase = prod.main
    def checked_phase(name):
        # This runs after the real READY handoff. Exercise harmless denied
        # operations on an existing synthetic credential-bearing process.
        assert name == phase and name in worker.NAMES
        assert all(os.environ.get(key) for key in worker.NAMES[name])
        assert os.readlink("/proc/self/fd/0") == "/dev/null" and not Path("/proc/self/fd/3").exists()
        try:
            ctypes.CDLL("libseccomp.so.2")  # installed on host, absent from the sealed root
        except OSError:
            pass
        else:
            raise ValueError("Unexpected host native library")
        try:
            Path("/etc/phase-mutation-probe").touch(exist_ok=False)
        except OSError as exc:
            assert exc.errno in (errno.EROFS, errno.EACCES) and os.statvfs("/").f_flag & os.ST_RDONLY
        else:
            raise ValueError("Sealed filesystem accepted a write")
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as probe:
            try:
                probe.connect("/var/run/docker.sock")
            except OSError as exc:
                assert exc.errno in (errno.ECONNREFUSED, errno.EACCES, errno.ENOTSOCK)
            else:
                raise ValueError("Unexpected Docker socket access")
        assert shutil.which("podman") is None
        assert shutil.which("docker") == str(Path(os.environ["MF_ROOT"]) / "bin/docker")
        assert shutil.which("docker", path="/usr/local/bin:/usr/bin:/bin") is None
        for tool in ("docker", "podman"):
            try:
                subprocess.run([tool, "--version"], env={"PATH":cfg["decoys"]},
                               stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                               stderr=subprocess.DEVNULL, check=False, timeout=3)
            except FileNotFoundError:
                pass
            else:
                raise ValueError("Host-only executable was reachable")
        if name == "export":
            probe = "import os,sys; from pathlib import Path; p=Path(sys.argv[1]); assert os.getuid()==61031 and not (p/'ram/producer').exists() and not (p/'vault').exists()"
            subprocess.run([sys.executable, "-IB", "-c", probe, os.environ["MF_ROOT"]],
                           env={}, check=True, timeout=10)
        return original_phase(name)
    with patch.object(worker, "validate", validate_with_cli), patch.object(prod.r2, "client", client), \
            patch.object(prod, "main", checked_phase):
        worker.execute(phase)


if __name__ == "__main__":
    os.umask(0o077)
    main()
