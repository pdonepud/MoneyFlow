"""Offline checks for frame rejection, endpoint binding, runtime evidence and handoff ordering."""
import contextlib
import hashlib
import io
import json
import os
from pathlib import Path
import socket
import stat
import struct
import subprocess
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

import production_broker as broker
import production_docker as docker
import production_seal as seal
import production_worker as worker


PROJECT = "a" * 20
SCRIPTS = Path(__file__).resolve().parent


def dump_request(mode):
    script = json.loads((SCRIPTS / "test_fixtures/supabase-3.4.0-dump.json").read_text())["scripts"][mode]
    options = docker.DUMP_OPTIONS[hashlib.sha256(script.encode()).hexdigest()]
    env = dict(PGHOST=f"db.{PROJECT}.supabase.co", PGUSER="postgres", PGDATABASE="postgres",
               PGPORT="5432", **options)
    args = ["run", "--rm", "--network", "host"]
    for field in ("PGPASSWORD", *env):
        args += ["-e", field]
    return dict(args=args + [docker.TAG, "bash", "-c", script, "--"], env=env)


class ProtocolTests(unittest.TestCase):
    def test_inline_ca_uses_only_the_reviewed_certificate_path(self):
        req = dump_request("role")
        req["env"]["PGSSLROOTCERT_PEM"] = "synthetic-public-root"
        i = req["args"].index(docker.TAG)
        req["args"][i:i] = ["-e", "PGSSLROOTCERT_PEM"]
        req["args"][-2] = docker.INLINE_CA + req["args"][-2]
        _, child = broker.command(json.dumps(req), "synthetic", lambda env: None)
        self.assertEqual(child["PGSSLROOTCERT"], "/tmp/supabase-root.crt")
        with self.assertRaisesRegex(ValueError, "root certificates"):
            broker.authorize_source(PROJECT, child)

    def test_routes_and_script_validation(self):
        for mode in ("role", "schema", "data"):
            req = dump_request(mode)
            args, child = broker.command(json.dumps(req), "synthetic", lambda e: broker.authorize_source(PROJECT, e))
            self.assertIn(docker.DIGEST, args)
            self.assertIn("--cap-drop=ALL", args)
            self.assertNotIn("PGPASSWORD", child)
            self.assertNotIn("PGPASSWORD", args)
        for host, user in ((f"db.{PROJECT}.invalid", "postgres"),
                           ("region.pooler.supabase.com", "postgres." + "b" * 20)):
            with self.subTest(host=host):
                req = dump_request("role")
                req["env"].update(PGHOST=host, PGUSER=user)
                with self.assertRaises(ValueError):
                    broker.command(json.dumps(req), "synthetic", lambda e: broker.authorize_source(PROJECT, e))

    def test_unexpected_dump_network_fails_before_endpoint_or_password(self):
        for mode in ("bridge", "none", "unreviewed"):
            req = dump_request("role")
            req["args"][3] = mode
            authorize = Mock()
            with self.assertRaises(ValueError):
                broker.command(json.dumps(req), "fixture", authorize)
            authorize.assert_not_called()

    def test_project_bound_pooler_and_verify_full_are_required(self):
        env = dict(PGHOST="region.pooler.supabase.com", PGUSER="postgres." + PROJECT,
                   PGDATABASE="postgres", PGPORT="5432", PGSSLMODE="verify-full")
        broker.authorize_source(PROJECT, env)
        for change in (dict(PGUSER="postgres"), dict(PGHOST="127.0.0.1"), dict(PGPORT="5433"),
                       dict(PGSSLMODE="require"), dict(PGSSLROOTCERT="/other"),
                       dict(PGSSLROOTCERT_PEM="fixture cert", PGSSLROOTCERT="/tmp/supabase-root.crt")):
            with self.subTest(fields=tuple(change)), self.assertRaises(ValueError):
                broker.authorize_source(PROJECT, dict(env, **change))

    def test_broker_normal_exit_requires_all_three_dump_responses(self):
        for replies in ([None, "role", None, "schema", "data"], [None] * 16):
            with self.subTest(replies=replies), patch.object(broker.os, "chmod"), \
                    patch.object(socket, "AF_UNIX", 1, create=True), \
                    patch.object(broker.socket, "socket") as socket_factory, \
                    patch.object(broker, "serve_one", side_effect=replies) as serve:
                listener = socket_factory.return_value.__enter__.return_value
                listener.accept.return_value = (socket_factory.return_value, None)
                if "data" in replies:
                    broker.listen("fixture", Mock(), 61031)
                    self.assertEqual([c.args[-1] for c in serve.call_args_list],
                                     ["role", "role", "schema", "schema", "data"])
                else:
                    with self.assertRaisesRegex(ValueError, "Incomplete dump sequence"):
                        broker.listen("fixture", Mock(), 61031)

    def test_out_of_order_request_exits_before_password_or_container(self):
        peer = Mock()
        peer.getsockopt.return_value = struct.pack("3i", 123, 61031, 61031)
        payload = json.dumps(dump_request("data")).encode()
        with patch.object(socket, "SO_PEERCRED", 17, create=True), \
                patch.object(broker, "receive", return_value=payload) as read, \
                patch.object(broker, "send") as send, patch.object(subprocess, "Popen") as start:
            with self.assertRaisesRegex(ValueError, "dump order"):
                broker.serve_one(peer, "fixture", lambda env: broker.authorize_source(PROJECT, env),
                                 61031, "/broker/docker", "role")
            read.assert_called_once_with(peer, broker.MAX_REQUEST)
            send.assert_not_called()
            start.assert_not_called()

    def test_invalid_frames_never_acknowledged_or_started(self):
        source = dump_request("data")
        bad = [b'{"args":[],"args":[],"env":{}}', b'{"args":["info"],"env":{}}']
        for extra in (["--privileged", "yes"], ["--volume", "/tmp"], ["--network", "other"]):
            bad.append(json.dumps(dict(source, args=source["args"][:2]+extra+source["args"][2:])).encode())
        bad.append(json.dumps(dict(source, args=source["args"][:-2]+["unexpected", "--"])).encode())
        bad.append(json.dumps(dict(source, env=dict(source["env"], PGPASSWORD="disposable"))).encode())
        for payload in bad:
            sock = Mock()
            sock.getsockopt.return_value = struct.pack("3i", 1, 61031, 61031)
            sock.recv.side_effect = [struct.pack("!I", len(payload)), payload]
            with patch.object(socket, "SO_PEERCRED", 17, create=True), patch("subprocess.Popen") as start:
                with self.assertRaises(ValueError):
                    broker.serve_one(sock, "test", lambda e: broker.authorize_source(PROJECT, e), 61031, "/broker/docker")
                start.assert_not_called()
                sock.sendall.assert_not_called()
                self.assertEqual(sock.recv.call_count, 2)  # length and metadata only

    def test_oversized_and_wrong_peer(self):
        sock = Mock()
        sock.recv.return_value = struct.pack("!I", broker.MAX_REQUEST + 1)
        with self.assertRaises(ValueError):
            broker.receive(sock, broker.MAX_REQUEST)
        sock.reset_mock()
        sock.getsockopt.return_value = struct.pack("3i", 1, 0, 0)
        with patch.object(socket, "SO_PEERCRED", 17, create=True), self.assertRaises(ValueError):
            broker.serve_one(sock, "test", Mock(), 61031, "/broker/docker")
        sock.recv.assert_not_called()

    @unittest.skipUnless(hasattr(socket, "SO_PEERCRED"), "requires Linux Unix sockets")
    def test_real_socket_protocol_password_on_stdin_only(self):
        req = dump_request("role")
        canary = "synthetic-" + os.urandom(18).hex()
        with tempfile.TemporaryDirectory() as tmp, contextlib.ExitStack() as stack:
            fake = Path(tmp) / "approved-docker-double"
            fake.write_text("#!/usr/bin/python3\nimport os,sys\np=sys.stdin.buffer.readline().strip()\n"
                            "assert p and all(p not in s.encode() for s in sys.argv + list(os.environ.values()))\n"
                            "print('synthetic rows')\n")
            fake.chmod(0o700)
            a, b = socket.socketpair()
            stack.callback(a.close)
            errors = []
            def run():
                try:
                    with b:
                        broker.serve_one(b, "test", lambda e: broker.authorize_source(PROJECT,e), os.getuid(), fake)
                except Exception as exc:
                    errors.append(type(exc).__name__)
            t = threading.Thread(target=run)
            t.start()
            out = io.BytesIO()
            a.settimeout(5)
            broker.request(a, req["args"], dict(req["env"], PGPASSWORD=canary), out)
            t.join(5)
            self.assertFalse(errors)
            self.assertEqual(out.getvalue(), b"synthetic rows\n")


class SealTests(unittest.TestCase):
    @unittest.skipUnless(os.name == "posix", "requires Bash")
    def test_hosted_prepare_ref_rejection_redacts_environment(self):
        sentinel = "disposable-diagnostic-marker"
        run = subprocess.run(["bash", SCRIPTS / "hosted_acceptance/run.sh", "prepare"],
                             env=dict(PATH="/usr/bin:/bin", GITHUB_REPOSITORY=sentinel),
                             capture_output=True, text=True)
        self.assertNotEqual(run.returncode, 0)
        self.assertEqual(run.stdout.splitlines(), ["checkpoint event.ref"])
        self.assertEqual(run.stderr.splitlines(), ["failed event.ref check_unsatisfied_or_unavailable"])

    @unittest.skipUnless(os.name == "posix", "requires Bash")
    def test_hosted_prepare_diagnostic_order_redaction_and_exit_status(self):
        # Assemble the sequence from the actual call sites, independently of
        # the reporter allowlist. Core policy is called between reads and services.
        import re
        def labels(source):
            return re.findall(r"\bprep_checkpoint ([a-z][a-z.-]*)", source)
        harness = labels((SCRIPTS / "hosted_acceptance/run.sh").read_text())
        shared = labels((SCRIPTS / "production_runner.sh").read_text())
        lifecycle = (SCRIPTS / "production_lifecycle.sh").read_text()
        policy, checks = lifecycle.split("suppressed_cores() {")
        reads, services = checks.split('  safe_core_policy ', 1)
        i = shared.index("workspace.create")
        sequence = harness[:5] + shared[:i] + labels(reads) + labels(policy) + labels(services) + shared[i:] + harness[5:]
        reporter = SCRIPTS / "hosted_acceptance/prepare_report.sh"
        child = """set -eu
status=$1; shift
for label; do printf 'MF_PREP %s\\n' "$label"; done
echo disposable-output-marker
echo disposable-error-marker >&2
exit "$status"
"""
        for count, status in [(n, 23) for n in range(1, len(sequence)+1)] + [(len(sequence), 0), (1, 0)]:
            with self.subTest(count=count, status=status):
                result = subprocess.run(["bash", "-c", 'set -euo pipefail; source "$1"; shift; report_preparation "$@"',
                                         "test", reporter, "bash", "-c", child, "child", str(status), *sequence[:count]],
                                        capture_output=True, text=True)
                complete = status == 0 and count == len(sequence)
                self.assertEqual(result.returncode, 0 if complete else status or 1)
                expected = ["checkpoint " + label for label in sequence[:count]]
                self.assertEqual(result.stdout.splitlines(), expected + (["preparation verified"] if complete else []))
                reason = "check_unsatisfied_or_unavailable" if status else "checkpoint_sequence_incomplete"
                self.assertEqual(result.stderr.splitlines(), [] if complete else [f"failed {sequence[count-1]} {reason}"])

    @unittest.skipUnless(os.name == "posix", "requires Linux launcher")
    def test_core_collectors_and_nonzero_limits_fail_closed(self):
        for pattern, soft, hard, crash, accepted in (
            ("core", "0", "0", "0", True), ("|collector", "0", "0", "0", False),
            ("", "0", "0", "0", False), ("core", "1", "0", "0", False),
            ("core", "0", "unlimited", "0", False), ("core", "0", "0", "1", False),
        ):
            run = subprocess.run(["bash", "-c", 'source "$1"; safe_core_policy "$2" "$3" "$4" "$5"',
                                  "test", SCRIPTS / "production_lifecycle.sh", pattern, soft, hard, crash])
            self.assertEqual(run.returncode == 0, accepted)

    @unittest.skipUnless(os.name == "posix", "requires Linux launcher")
    def test_vault_cleanup_requires_conclusive_mount_probes(self):
        code = """source "$1"
calls=0
mountpoint() {
  calls=$((calls+1))
  if ((calls == 1)); then return "$before"; else return "$after"; fi
}
findmnt() { echo tmpfs; }
sudo() { [[ "$*" == "-n umount /fixture/vault" ]]; }
discard_vault /fixture "$mode"
"""
        for before, after, mode, ok in (
            (32, 0, "optional", True), (32, 0, "required", False),
            (1, 0, "optional", False), (0, 1, "required", False),
            (0, 0, "required", False), (0, 32, "required", True),
        ):
            with self.subTest(before=before, after=after, mode=mode):
                result = subprocess.run(["bash", "-c", code, "test", SCRIPTS / "production_lifecycle.sh"],
                                        env=dict(PATH="/usr/bin:/bin", before=str(before), after=str(after), mode=mode))
                self.assertEqual(result.returncode == 0, ok)

    @unittest.skipUnless(os.name == "posix", "requires Linux launcher")
    def test_unconfirmed_stop_blocks_sign_and_upload(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "moneyflow-prod.12345678"
            control = root / "control"
            control.mkdir(parents=True)
            (control / "export.ok").write_text("a"*64 + "\n")
            (control / "sign.ok").touch()
            launcher = Path(tmp) / "production_phase.sh"
            launcher.write_bytes((SCRIPTS / launcher.name).read_bytes())
            (Path(tmp) / "production_namespace.py").touch()
            (Path(tmp) / "production_lifecycle.sh").write_text(
                'phase_users_idle() { return 0; }\nsuppressed_cores() { return 0; }\n'
                'stop_verified_unit() { [[ "$1" != *-broker.service ]]; }\n'
                'discard_vault() { return 0; }\nno_dump_containers() { return 0; }\n')
            for phase in ("sign", "upload"):
                env = dict(MF_ROOT=str(root), RUNNER_TEMP=tmp, PATH="/usr/bin:/bin")
                env.update({key: "disposable" for key in worker.NAMES[phase]})
                run = subprocess.run(["bash", launcher, phase], env=env, capture_output=True, timeout=5)
                self.assertNotEqual(run.returncode, 0)
                self.assertFalse((control / (phase + ".used")).exists())

    @unittest.skipUnless(os.name == "posix", "requires Linux cleanup shell")
    def test_cleanup_checks_units_processes_and_docker_without_workspace(self):
        with tempfile.TemporaryDirectory() as tmp:
            # Substitute the host inventory commands only. The job directory never exists.
            root = Path(tmp) / "moneyflow-prod.12345678"
            script = (SCRIPTS / "production_runner.sh").read_text().replace("/usr/bin/docker", "fixture_docker")
            runner = Path(tmp) / "production_runner.sh"
            runner.write_text(script)
            (Path(tmp) / "production_lifecycle.sh").touch()
            code = """source "$1"
stop_verified_unit() { echo "unit $1" >> "$RUNNER_TEMP/calls"; return 1; }
phase_users_idle() { echo processes >> "$RUNNER_TEMP/calls"; return 1; }
fixture_docker() { echo docker >> "$RUNNER_TEMP/calls"; return 1; }
cleanup
"""
            run = subprocess.run(["bash", "-c", code, "test", runner],
                                 env=dict(MF_ROOT=str(root), RUNNER_TEMP=tmp, PATH="/usr/bin:/bin"))
            self.assertNotEqual(run.returncode, 0)
            calls = (Path(tmp) / "calls").read_text().splitlines()
            self.assertIn("unit " + root.name + "-broker.service", calls)
            self.assertIn("unit " + root.name + "-sign.service", calls)
            self.assertEqual(calls[-2:], ["processes", "docker"])

    def test_fingerprint_changes_for_missing_changed_or_additional_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            tree = Path(tmp)
            file = tree / "library"
            file.write_bytes(b"reviewed bytes")
            approved = seal.tree_digest(tree)
            file.write_bytes(b"altered bytes!")
            self.assertNotEqual(approved, seal.tree_digest(tree))
            file.unlink()
            self.assertNotEqual(approved, seal.tree_digest(tree))
            file.write_bytes(b"reviewed bytes")
            self.assertEqual(approved, seal.tree_digest(tree))
            (tree / "unreviewed").touch()
            self.assertNotEqual(approved, seal.tree_digest(tree))

    def test_rejection_before_read_or_ready(self):
        with patch.dict(os.environ, MF_ROOT="/synthetic"), patch.object(worker,"validate",side_effect=ValueError), \
                patch.object(worker.os,"write") as ready, patch.object(worker,"read_handoff") as read, \
                patch.object(worker.backup,"main") as run:
            for phase in worker.NAMES:
                with self.assertRaises(ValueError):
                    worker.execute(phase)
            ready.assert_not_called()
            read.assert_not_called()
            run.assert_not_called()

    @unittest.skipUnless(os.name == "posix", "requires Bash and FIFOs")
    def test_real_launcher_releases_only_after_ready(self):
        for mode in ("no", "gate-reject", "yes"):
            accepted = mode == "yes"
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as tmp:
                base = Path(tmp)
                root = base / "moneyflow-prod.12345678"
                control = root / "control"
                control.mkdir(parents=True, mode=0o700)
                for name in ("policy.credentials", "policy.ready"):
                    os.mkfifo(control / name, 0o600)
                # This double replaces only the service manager. The real
                # launcher must strip the secret even from its privileged child.
                sudo = base / "sudo"
                sudo.write_text("""#!/usr/bin/python3
import os, pathlib, sys
root = pathlib.Path(os.environ["MF_ROOT"])
if sys.argv[2] == "systemctl": sys.exit(0)
assert "MF_POLICY_B64" not in os.environ
with (root/"control/policy.credentials").open("rb",buffering=0) as reader:
    with (root/"control/policy.ready").open("w") as ready:
        if os.environ["ACCEPT"] != "no":
            ready.write("READY\\n")
            ready.flush()
            if os.environ["ACCEPT"] == "gate-reject":
                assert reader.read(32) == b""
                (root/"rejected").touch()
                sys.exit(3)
            assert reader.read(32) == b"disposable-control-value\\0"
            (root/"delivered").touch()
        else:
            import select
            assert not select.select([reader],[],[],0.2)[0]
            (root/"rejected").touch()
            sys.exit(3)
""")
                sudo.chmod(0o700)
                # Isolate the FIFO protocol from host systemd/core configuration.
                launcher = base / "production_phase.sh"
                launcher.write_bytes((SCRIPTS / launcher.name).read_bytes())
                (base / "production_namespace.py").touch()
                probe = base / "inspect.py"
                probe.write_text("""import os
from pathlib import Path
root = Path(os.environ["MF_ROOT"])
for fd in Path("/proc/self/fd").iterdir():
    try:
        target = os.readlink(fd)
    except FileNotFoundError:
        continue
    assert target not in {str(root/"control/policy.credentials"), str(root/"control/policy.ready")}
(root/"checked").touch()
""")
                (base / "production_lifecycle.sh").write_text(
                    'suppressed_cores() { if [[ -n $writer ]]; then /usr/bin/python3 "$RUNNER_TEMP/inspect.py" && '
                    '[[ $ACCEPT != gate-reject ]]; fi; }\nphase_users_idle() { return 0; }\n'
                    "stop_verified_unit() { return 0; }\ndiscard_vault() { return 0; }\n")
                result = subprocess.run(["/bin/bash", "-p", launcher, "policy"],
                                        env=dict(PATH=f"{tmp}:/usr/bin:/bin", RUNNER_TEMP=tmp, MF_ROOT=str(root),
                                                 MF_POLICY_B64="disposable-control-value",
                                                 ACCEPT=mode),
                                        capture_output=True, timeout=10)
                self.assertEqual(result.returncode == 0, accepted)
                self.assertEqual((root / "checked").exists(), mode != "no")
                self.assertEqual((root / "delivered").exists(), accepted)
                self.assertEqual((root / "rejected").exists(), not accepted)
                self.assertNotIn(b"disposable-control-value", result.stdout + result.stderr)
