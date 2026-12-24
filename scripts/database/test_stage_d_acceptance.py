"""Local Stage D harness checks; Docker and the job-specific mount are simulated here."""
import base64
import io
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import zipfile

import stage_d_audit as audit
import stage_d_producer as producer


class StageDTests(unittest.TestCase):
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
            shim.write_text("""#!/usr/bin/python3 -B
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
""" % str(wrapper))
            shim.chmod(0o700)
            umask = os.umask(0o077)
            self.addCleanup(os.umask, umask)
            with patch("os.path.ismount", side_effect=lambda p: Path(p) == root/"ram"), \
                    patch.dict(os.environ, {"TMPDIR":str(root/"ram/scratch"), "PATH":"/usr/bin:/bin",
                                            "HOME":str(root/"ram/home")}, clear=True), \
                    patch.object(tempfile, "tempdir", str(root/"ram/scratch")):
                producer.exercise(root, "1234", "1")
