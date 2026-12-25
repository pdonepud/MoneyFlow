"""Local Stage D harness checks; Docker and the job-specific mount are simulated here."""
import base64
import hashlib
import io
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
import zipfile

import stage_d_audit as audit
import stage_d_producer as producer


class StageDTests(unittest.TestCase):
    @unittest.skipUnless(sys.platform.startswith("linux") and shutil.which("dpkg-deb"), "requires Debian tools")
    def test_package_check_compares_the_selected_python_bytes(self):
        scripts = Path(__file__).resolve().parent
        runner = subprocess.check_output(["awk", "-v", "source=runner", "-f", scripts / "stage_d_checkpoints.awk",
                                          scripts / "production_runner.sh"], text=True)
        package_check = runner.split("check_package() {\n", 1)[1].split("\n}", 1)[0]
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            payload = root / "pkg/usr/bin/python3.12"
            payload.parent.mkdir(parents=True)
            payload.write_bytes(b"approved interpreter fixture")
            control = root / "pkg/DEBIAN/control"
            control.parent.mkdir()
            control.parent.chmod(0o755)
            control.write_text("Package: fixture\nArchitecture: amd64\nVersion: 1\n"
                               "Maintainer: Fixture <test@example.invalid>\nDescription: disposable\n")
            package = root / "fixture.deb"
            subprocess.run(["dpkg-deb", "--build", root / "pkg", package], check=True, capture_output=True)
            digest = hashlib.sha256(package.read_bytes()).hexdigest()
            selected = root / "python/usr/bin/python3.12.elf"
            selected.parent.mkdir(parents=True)
            script = ("set -euo pipefail\nexec 3>/dev/null\ncurl() { cp fixture.deb package.deb; }\n"
                      "check_package() {\n" + package_check + "\n}\ncheck_package unused \"$1\" python3.12")
            for content, expected in ((payload.read_bytes(), 0), (b"unexpected interpreter fixture", 1)):
                selected.write_bytes(content)
                result = subprocess.run(["bash", "-c", script, "check", digest], cwd=root,
                                        env=dict(MF_ROOT=tmp, PATH="/usr/bin:/bin"), capture_output=True)
                self.assertEqual(result.returncode, expected)

    @unittest.skipUnless(sys.platform.startswith("linux"), "uses the Linux package installer")
    def test_bad_runtime_package_stops_before_extraction_or_python(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            curl = root / "curl"
            curl.write_text('#!/bin/bash\nprintf corrupt > "${!#}"\n')
            curl.chmod(0o700)
            for name in ("dpkg-deb", "python3", "python3.12"):
                forbidden = root / name
                forbidden.write_text('#!/bin/sh\ntouch "$HOME/unexpected"\nexit 73\n')
                forbidden.chmod(0o700)
            installer = Path(__file__).with_name("stage_d_python.sh")
            proc = subprocess.run(["/bin/bash", installer, root], capture_output=True,
                                  env=dict(PATH=f"{root}:/usr/bin:/bin", HOME=tmp))
            self.assertNotEqual(proc.returncode, 0)
            self.assertTrue((root / "python/package.deb").is_file())
            self.assertFalse((root / "unexpected").exists())
            self.assertFalse((root / "python/usr/bin/python3").exists())

    @unittest.skipUnless(os.getenv("STAGE_D_TEST_RUNTIME_ROOT"), "requires installed disposable runtime")
    def test_private_runtime_and_child_ignore_host_python(self):
        root = Path(os.environ["STAGE_D_TEST_RUNTIME_ROOT"])
        python = root / "sdk/bin/python"
        verify = Path(__file__).with_name("stage_d_verify_python.py").resolve()
        with tempfile.TemporaryDirectory() as tmp:
            for name in ("python", "python3", "python3.12"):
                decoy = Path(tmp) / name
                decoy.write_text("#!/bin/sh\nexit 73\n")
                decoy.chmod(0o700)
            env = dict(PATH=tmp, PYTHONHOME=tmp, PYTHONPATH=tmp, HOME=tmp)
            subprocess.run([python, "-IB", "-c",
                            "import subprocess,sys; subprocess.run([sys.executable, '-IB', *sys.argv[1:]], check=True)",
                            verify, root, "sdk"], env=env, check=True)
            # Even a system interpreter reporting the same upstream version
            # must fail the private prefix, ABI, ELF and import-path contract.
            host = subprocess.run(["/usr/bin/python3", "-IB", verify, root, "sdk"],
                                  env=env, capture_output=True)
            self.assertNotEqual(host.returncode, 0)
            self.assertIn(b"Private Python verification failed", host.stderr)

    def logs(self, payload):
        stream = io.BytesIO()
        with zipfile.ZipFile(stream, "w") as z:
            z.writestr("first.txt", "clean first step")
            z.writestr("nested/final.txt", payload)
        return stream.getvalue()

    def test_scan_all_logs(self):
        value = b"disposable-audit-canary"
        self.assertEqual(audit.scan(self.logs(b"ok"), [value]), 2)
        with self.assertRaisesRegex(ValueError, "ref observation"):
            audit.scan(self.logs(b"wrong-ref"), [value], b"expected-ref")
        self.assertEqual(audit.scan(self.logs(b"expected-ref"), [value], b"expected-ref"), 2)
        for leaked in (value, base64.b64encode(value), value.hex().encode(), b"AGE-SECRET-"+b"KEY-example"):
            with self.assertRaisesRegex(ValueError, "Sensitive marker"):
                audit.scan(self.logs(leaked), [value])

    @unittest.skipUnless(os.name == "posix" and os.getenv("MONEYFLOW_TEST_AGE_BIN"), "requires verified Linux age")
    def test_producer_phases(self):
        age = Path(os.environ["MONEYFLOW_TEST_AGE_BIN"])
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for name in ("tools","bin","ram","ram/home","ram/work/supabase","ram/objects","ram/scratch","ram/upload-home"):
                (root/name).mkdir(mode=0o700, parents=True)
            for name in ("age", "age-keygen"):
                (root/"tools"/name).symlink_to(age.with_name(name))
            cli = root/"tools/supabase"
            cli.write_text('#!/bin/sh\n[ "$1" = --version ] || exit 42\necho 3.4.0\n')
            cli.chmod(0o700)
            # Execute the actual wrapper; replace only Docker's final subprocess.
            wrapper = Path(producer.__file__).with_name("production_docker.py").resolve()
            shim = root/"bin/docker"
            shim.write_text("""#!%s -IB
import os, runpy, sys
from unittest.mock import Mock, patch
def backend(argv, *, env, input):
    assert input.startswith(b'mfstageD-') and 'PGPASSWORD' not in env
    assert '--log-driver=none' in argv and '--pull=never' in argv
    assert argv[-2].endswith('printf "SELECT 42;\\\\n"')
    print('SELECT 42;')
    return Mock(returncode=0)
with patch('subprocess.run', side_effect=backend):
    runpy.run_path(%r, run_name='__main__')
""" % (sys.executable, str(wrapper)))
            shim.chmod(0o700)
            umask = os.umask(0o077)
            self.addCleanup(os.umask, umask)
            with patch("os.path.ismount", side_effect=lambda p: Path(p) == root/"ram"), \
                    patch.dict(os.environ, {"TMPDIR":str(root/"ram/scratch"), "PATH":"/usr/bin:/bin",
                                            "HOME":str(root/"ram/home")}, clear=True), \
                    patch.object(tempfile, "tempdir", str(root/"ram/scratch")):
                producer.exercise(root, "1234", "1")
