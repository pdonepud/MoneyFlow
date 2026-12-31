"""Exercise the pinned executable's actual dump command resolution with no daemon or secrets."""
import os
from pathlib import Path
import subprocess
import tempfile


def check(cli, probe_bin, scratch):
    if Path("/proc/net/route").read_text().splitlines()[1:]:
        raise RuntimeError("CLI evidence requires a disconnected network namespace")
    with tempfile.TemporaryDirectory(dir=scratch) as tmp:
        home = Path(tmp)
        (home / "supabase").mkdir()
        (home / "supabase/config.toml").write_text('project_id = "probe"\n[db]\nmajor_version = 17\n')
        for mode, flags in (("role", ["--role-only"]), ("schema", []),
                            ("data", ["--data-only", "--use-copy", "-x", "storage.buckets_vectors",
                                      "-x", "storage.vector_indexes"])):
            subprocess.run([cli, "db", "dump", "--workdir", home, "--db-url",
                            "postgresql://postgres@127.0.0.1:5432/postgres", *flags],
                           cwd=home, env={"HOME": tmp, "TMPDIR": tmp, "PATH": str(probe_bin)},
                           stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL, check=True, timeout=30)
            witness = home / ("observed-" + mode)
            if witness.read_bytes() != b"docker host":
                raise RuntimeError("Missing CLI command or network evidence")
