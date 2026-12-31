"""Offline regressions for the production Python bootstrap and its installed runtime."""
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest


SCRIPTS = Path(__file__).resolve().parent


@unittest.skipUnless(sys.platform.startswith("linux"), "requires the Linux job layout")
class ProductionPythonTests(unittest.TestCase):
    def test_workflow_handoffs_require_the_private_sdk(self):
        workflow = SCRIPTS.parents[1] / ".github/workflows/production-database-backup.yml"
        commands = [line.strip() for line in workflow.read_text().splitlines()
                    if "scripts/database/production_phase.sh" in line]
        phases = ("policy", "signer", "export", "sign", "upload")
        self.assertEqual(commands, [f'exec /bin/bash -p scripts/database/production_phase.sh {phase}'
                                    for phase in phases])
        for command in commands:
            result = subprocess.run(["bash", "-c", command], capture_output=True, cwd=SCRIPTS.parents[1],
                                    env=dict(PATH="/usr/bin:/bin"))
            self.assertNotEqual(result.returncode, 0)

    def test_bad_package_rejected_before_extraction_or_python(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "tools").mkdir(mode=0o700)
            (root / "curl").write_text('#!/bin/bash\nprintf corrupt > "${!#}"\n')
            (root / "curl").chmod(0o700)
            for name in ("dpkg-deb", "python3", "python3.12"):
                tool = root / name
                tool.write_text('#!/bin/sh\ntouch "$HOME/unexpected"\nexit 73\n')
                tool.chmod(0o700)
            result = subprocess.run(["bash", SCRIPTS / "production_python.sh", root],
                                    env=dict(HOME=tmp, PATH=f"{tmp}:/usr/bin:/bin"), capture_output=True)
            self.assertNotEqual(result.returncode, 0)
            self.assertEqual((root / "python/package.deb").read_bytes(), b"corrupt")
            self.assertFalse((root / "unexpected").exists())
            self.assertFalse((root / "sdk").exists())

    def test_incomplete_lock_rejected_before_download(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            installer = root / "production_python.sh"
            shutil.copyfile(SCRIPTS / installer.name, installer)
            (root / "production_python.lock").write_bytes(b"")
            (root / "curl").write_text('#!/bin/sh\ntouch "$HOME/downloaded"\nexit 73\n')
            (root / "curl").chmod(0o700)
            p = subprocess.run(["bash", installer, root], capture_output=True,
                               env=dict(HOME=tmp, PATH=f"{tmp}:/usr/bin:/bin"))
            self.assertNotEqual(p.returncode, 0)
            self.assertFalse((root / "downloaded").exists())
            self.assertFalse((root / "sdk").exists())

    @unittest.skipUnless(os.getenv("MONEYFLOW_TEST_PYTHON_ROOT"), "requires installed private runtime")
    def test_installed_child_helper_and_phase_ignore_host_python(self):
        root = Path(os.environ["MONEYFLOW_TEST_PYTHON_ROOT"])
        sdk = root / "sdk/bin/python"
        verifier = SCRIPTS / "verify_production_python.py"
        with tempfile.TemporaryDirectory() as tmp:
            for name in ("python", "python3", "python3.12"):
                decoy = Path(tmp) / name
                decoy.write_text("#!/bin/sh\nexit 73\n")
                decoy.chmod(0o700)
            env = dict(PATH=tmp, HOME=tmp, PYTHONPATH=tmp, PYTHONHOME=tmp)
            subprocess.run([sdk, "-IB", "-c",
                            "import subprocess,sys; subprocess.run([sys.executable,'-IB',*sys.argv[1:]],check=True)",
                            verifier, root, "sdk"], env=env, check=True)
            host = subprocess.run(["/usr/bin/python3", "-IB", verifier, root, "sdk"], env=env, capture_output=True)
            self.assertNotEqual(host.returncode, 0)
            self.assertIn(b"Private Python verification failed", host.stderr)
            self.assertFalse((root / "bin/docker").exists())
            if (root / "sealed/opt").exists():
                from production_seal import shim_bytes
                helper = root / "sealed" / root.relative_to("/") / "bin/docker"
                self.assertEqual(helper.read_bytes(), shim_bytes(root))
            for phase in ("policy", "signer", "export", "sign", "upload"):
                p = subprocess.run([sdk, "-IB", SCRIPTS / "production_backup.py", phase],
                                   env=env, cwd=tmp, capture_output=True)
                self.assertNotEqual(p.returncode, 0)
                self.assertEqual(p.stderr.strip(), b"Protected backup step failed")
