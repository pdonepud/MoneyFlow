"""Portable guard tests only; no local PostgreSQL process is launched."""
from pathlib import Path
import os
import subprocess
import tempfile
import unittest
from unittest.mock import Mock, patch

import native_smoke as smoke


def valid_parity():
    return {"finance": [{"id": 1}, {"id": 2}], "identity": [{"id": 1}],
            "objects": [{"id": 1}], "reader_select": True, "reader_insert": False}


class SmokeGuardTests(unittest.TestCase):
    def test_environment_isolated(self):
        root = Path("synthetic-root")
        with patch.dict(os.environ, {"PGPASSWORD": "decoy", "AWS_SECRET_ACCESS_KEY": "decoy",
                                     "SUPABASE_ACCESS_TOKEN": "decoy", "PGSERVICE": "decoy"}):
            env = smoke.environment(root, root / "socket")
        self.assertEqual(env["PGHOST"], str(root / "socket"))
        self.assertEqual(env["PGPASSWORD"], "synthetic-unused")
        self.assertNotIn("AWS_SECRET_ACCESS_KEY", env)
        self.assertNotIn("SUPABASE_ACCESS_TOKEN", env)
        self.assertNotIn("PGSERVICE", env)

    def test_unexpected_socket_rejected(self):
        with self.assertRaises(smoke.SmokeError):
            smoke.environment(Path("private-root"), Path("other-root/socket"))

    def test_expected_parity(self):
        smoke.verify_parity(valid_parity(), valid_parity(), [1, 1, 1], [0, 0, 0])

    def test_changed_row_rejected(self):
        target = valid_parity()
        target["finance"][0]["id"] = 99
        with self.assertRaises(smoke.SmokeError):
            smoke.verify_parity(valid_parity(), target, [1, 1, 1], [0, 0, 0])

    def test_extra_grant_rejected(self):
        source = valid_parity()
        source["reader_insert"] = True
        with self.assertRaises(smoke.SmokeError):
            smoke.verify_parity(source, source, [1, 1, 1], [0, 0, 0])

    def test_exclusion_drift_rejected(self):
        with self.assertRaises(smoke.SmokeError):
            smoke.verify_parity(valid_parity(), valid_parity(), [1, 1, 1], [0, 1, 0])

    def test_empty_fixture_rejected(self):
        source = valid_parity()
        source["finance"] = []
        with self.assertRaises(smoke.SmokeError):
            smoke.verify_parity(source, source, [1, 1, 1], [0, 0, 0])

    @unittest.skipIf(os.name != "nt", "Windows-specific guard")
    def test_live_smoke_refuses_windows(self):
        with self.assertRaises(smoke.SmokeError):
            smoke.run()


class LifecycleTests(unittest.TestCase):
    def setUp(self):
        self.scratch = self.enterContext(tempfile.TemporaryDirectory())
        self.root = Path(self.scratch)
        self.cluster = smoke.Cluster(self.root / "cluster")
        self.process = Mock(pid=4410)
        self.process.poll.return_value = None
        self.process.wait.return_value = 0
        self.identity = smoke.PostmasterIdentity(121, (22, 33))
        self.signal = self.enterContext(patch.object(smoke.signal, "pidfd_send_signal", create=True))
        # Isolate the fake pidfd close from real tempfile and pathlib operations.
        self.enterContext(patch.object(smoke, "os", Mock(wraps=os)))
        self.close = smoke.os.close
        self.close.return_value = None

    def tracked(self):
        self.cluster.process = self.process
        self.cluster.pidfd = 17
        self.cluster.identity = self.identity

    def mock_launch(self):
        tools = self.root / "tools"
        tools.mkdir()
        (tools / "postgres").touch()
        self.enterContext(patch.object(smoke, "PG_BIN", tools))
        self.enterContext(patch.object(smoke, "command"))
        self.enterContext(patch.object(smoke.os, "pidfd_open", return_value=17, create=True))
        self.enterContext(patch.object(smoke, "postmaster_identity", return_value=self.identity))
        return self.enterContext(patch.object(smoke.subprocess, "Popen", return_value=self.process))

    def test_start_timeout_before_pid_file_reaps_but_retains_workspace(self):
        launch = self.mock_launch()
        with patch.object(smoke.time, "monotonic", side_effect=[0, 1, 31]), patch.object(smoke.time, "sleep"):
            with self.assertRaisesRegex(smoke.SmokeError, "startup timed out"):
                self.cluster.start()
        self.assertIs(self.cluster.process, self.process)
        self.assertTrue(self.cluster.startup_timed_out)
        self.assertFalse(self.cluster.pid_file.exists())
        with patch.object(smoke.shutil, "rmtree") as remove:
            with self.assertRaisesRegex(smoke.SmokeError, "cleanup unverified"):
                smoke.cleanup(self.root, self.cluster)
        launch.assert_called_once()
        self.signal.assert_called_once_with(17, smoke.signal.SIGINT)
        self.process.wait.assert_called_once_with(timeout=smoke.STOP_TIMEOUT)
        remove.assert_not_called()

    def test_startup_failure_after_creation_preserves_owned_handle(self):
        self.mock_launch()
        self.process.poll.return_value = 1
        with self.assertRaisesRegex(smoke.SmokeError, "exited during startup"):
            self.cluster.start()
        self.assertIs(self.cluster.process, self.process)
        with self.assertRaisesRegex(smoke.SmokeError, "cleanup unverified"):
            self.cluster.stop()
        self.signal.assert_not_called()
        self.close.assert_called_once_with(17)

    def test_private_startup_and_fast_shutdown(self):
        launch = self.mock_launch()
        state = [str(self.cluster.data), "", str(self.cluster.socket), "0700", smoke.PORT, False, "170012", "off"]
        private_dir = Mock(st_mode=0o40700, st_uid=501)
        with patch.object(self.cluster, "ready_on_private_socket", return_value=True), patch.object(
            self.cluster, "verify_socket_peer"
        ) as peer, patch.object(self.cluster, "query", return_value=state) as query, patch.object(
            smoke.Path, "lstat", return_value=private_dir
        ), patch.object(smoke, "require_absent"), patch.object(smoke.os, "geteuid", return_value=501, create=True):
            self.cluster.start()
        argv = launch.call_args.args[0]
        self.assertEqual(argv[0], str(smoke.PG_BIN / "postgres"))
        self.assertEqual(argv[argv.index("-h") + 1], "")
        self.assertEqual(argv[argv.index("-k") + 1], str(self.cluster.socket))
        self.assertTrue(launch.call_args.kwargs["close_fds"])
        self.assertTrue(launch.call_args.kwargs["start_new_session"])
        peer.assert_called_once()
        self.assertEqual(query.call_args.args, (smoke.LISTENER,))
        self.assertLessEqual(query.call_args.kwargs["timeout"], 5)
        with patch.object(self.cluster, "verify_cleanup") as verify:
            self.cluster.stop()
            self.cluster.stop()
        self.assertEqual(verify.call_count, 2)
        self.signal.assert_called_once_with(17, smoke.signal.SIGINT)
        self.process.wait.assert_called_once_with(timeout=smoke.STOP_TIMEOUT)
        self.close.assert_called_once_with(17)
        self.assertTrue(self.cluster.stopped)

    def test_missing_pid_file_never_reports_ready(self):
        self.tracked()
        self.assertFalse(self.cluster.ready_on_private_socket())
        self.signal.assert_not_called()

    def test_preexisting_pid_file_prevents_launch(self):
        launch = self.mock_launch()

        def stale_pid_file(*args, **kwargs):
            self.cluster.data.mkdir()
            self.cluster.pid_file.write_text("9966\n", encoding="ascii")

        with patch.object(smoke, "command", side_effect=stale_pid_file):
            with self.assertRaisesRegex(smoke.SmokeError, "remaining synthetic path"):
                self.cluster.start()
        launch.assert_not_called()
        self.signal.assert_not_called()

    def test_pid_file_other_pid_does_not_authorize_signal(self):
        self.tracked()
        self.cluster.data.mkdir(parents=True)
        self.cluster.pid_file.write_text("9966\n", encoding="ascii")
        with self.assertRaisesRegex(smoke.SmokeError, "tracked supervisor"):
            self.cluster.ready_on_private_socket()
        with patch.object(smoke, "postmaster_identity", return_value=self.identity), patch.object(
            smoke, "require_no_children"
        ):
            with self.assertRaisesRegex(smoke.SmokeError, "cleanup unverified"):
                self.cluster.stop()
        self.signal.assert_called_once_with(17, smoke.signal.SIGINT)

    def test_pid_file_wrong_cluster_prevents_readiness(self):
        self.tracked()
        self.cluster.data.mkdir(parents=True)
        records = ["4410", "/different/cluster", "1", smoke.PORT, str(self.cluster.socket), "", "", "ready"]
        self.cluster.pid_file.write_text("\n".join(records) + "\n", encoding="ascii")
        with self.assertRaisesRegex(smoke.SmokeError, "private listener"):
            self.cluster.ready_on_private_socket()
        self.signal.assert_not_called()

    def test_socket_other_peer_prevents_startup(self):
        self.tracked()
        with patch.object(smoke.socket, "AF_UNIX", 1, create=True), patch.object(
            smoke.socket, "SO_PEERCRED", 17, create=True
        ), patch.object(
            smoke.socket, "socket"
        ) as open_socket, patch.object(smoke.os, "geteuid", return_value=501, create=True):
            peer = open_socket.return_value.__enter__.return_value
            peer.getsockopt.return_value = smoke.struct.pack("@iII", 9966, 501, 501)
            with self.assertRaisesRegex(smoke.SmokeError, "peer identity mismatch"):
                self.cluster.verify_socket_peer(1)
        self.signal.assert_not_called()

    def test_shutdown_timeout_never_removes_workspace_or_retries_signal(self):
        self.tracked()
        self.process.wait.side_effect = subprocess.TimeoutExpired("postgres", smoke.STOP_TIMEOUT)
        with patch.object(smoke, "postmaster_identity", return_value=self.identity), patch.object(
            smoke.shutil, "rmtree"
        ) as remove:
            for _ in range(2):
                with self.assertRaisesRegex(smoke.SmokeError, "cleanup unverified"):
                    smoke.cleanup(self.root, self.cluster)
        remove.assert_not_called()
        self.signal.assert_called_once_with(17, smoke.signal.SIGINT)
        self.process.wait.assert_called_once_with(timeout=smoke.STOP_TIMEOUT)

    def test_forced_or_abnormal_exit_is_unverified(self):
        self.tracked()
        self.process.wait.return_value = -9
        with patch.object(smoke, "postmaster_identity", return_value=self.identity), patch.object(
            self.cluster, "verify_cleanup"
        ) as verify:
            with self.assertRaisesRegex(smoke.SmokeError, "cleanup unverified"):
                self.cluster.stop()
        verify.assert_not_called()
        self.assertFalse(self.cluster.stopped)

    def test_adopted_descendant_blocks_directory_removal_without_signalling_it(self):
        self.tracked()
        proc = self.root / "proc"
        descendant = proc / "9966"
        descendant.mkdir(parents=True)
        (descendant / "stat").write_text(
            f"9966 (child with ) chars) S {os.getpid()} 9966 9966 " + "0 " * 16, encoding="ascii"
        )
        with patch.object(smoke, "postmaster_identity", return_value=self.identity), patch.object(
            smoke, "PROC", proc
        ), patch.object(smoke.shutil, "rmtree") as remove:
            with self.assertRaisesRegex(smoke.SmokeError, "cleanup unverified"):
                smoke.cleanup(self.root, self.cluster)
        remove.assert_not_called()
        self.signal.assert_called_once_with(17, smoke.signal.SIGINT)

    def test_unlinked_socket_still_listed_blocks_cleanup(self):
        proc = self.root / "proc"
        (proc / "net").mkdir(parents=True)
        (proc / "net" / "unix").write_bytes(
            b"Num RefCount Protocol Flags Type St Inode Path\n"
            b"00: 2 0 00010000 0001 01 901 " + os.fsencode(self.cluster.socket_path) + b"\n"
        )
        with patch.object(smoke, "PROC", proc):
            with self.assertRaisesRegex(smoke.SmokeError, "socket remains bound"):
                self.cluster.verify_cleanup()

    def test_verified_cleanup_removes_only_the_fixture_workspace(self):
        self.tracked()
        proc = self.root / "proc"
        (proc / "net").mkdir(parents=True)
        (proc / "net" / "unix").write_bytes(b"Num RefCount Protocol Flags Type St Inode Path\n")
        self.cluster.root.mkdir()
        (self.cluster.root / "postgres.log").touch()
        with patch.object(smoke, "postmaster_identity", return_value=self.identity), patch.object(
            smoke, "PROC", proc
        ):
            smoke.cleanup(self.cluster.root, self.cluster)
        self.assertFalse(self.cluster.root.exists())
        self.assertTrue(proc.is_dir())
        self.signal.assert_called_once_with(17, smoke.signal.SIGINT)
        self.process.wait.assert_called_once_with(timeout=smoke.STOP_TIMEOUT)

    def test_unreadable_resource_is_not_absent(self):
        with patch.object(smoke.Path, "lstat", side_effect=PermissionError):
            with self.assertRaises(PermissionError):
                smoke.require_absent(self.cluster.socket_lock)

    def test_missing_or_reused_identity_cannot_signal_a_live_process(self):
        for observation in (FileNotFoundError(), smoke.PostmasterIdentity(122, (22, 33))):
            with self.subTest(observation=type(observation).__name__):
                self.cluster = smoke.Cluster(self.root / "cluster")
                self.tracked()
                with patch.object(smoke, "postmaster_identity", side_effect=[observation]):
                    with self.assertRaisesRegex(smoke.SmokeError, "cleanup unverified"):
                        self.cluster.stop()
        self.signal.assert_not_called()

    def test_cleanup_failure_preserves_original_error(self):
        original = smoke.SmokeError("Original export failure")
        with patch.object(smoke.sys, "platform", "linux"), patch.object(
            smoke.os, "getuid", return_value=1000, create=True
        ), patch.object(smoke.os, "umask"), patch.object(smoke, "enable_subreaper"), patch.object(
            smoke.tempfile, "mkdtemp", return_value=self.scratch
        ), patch.object(smoke, "inventory", side_effect=original), patch.object(
            smoke, "cleanup", side_effect=smoke.SmokeError(smoke.CLEANUP_UNVERIFIED)
        ):
            with self.assertRaises(smoke.SmokeError) as raised:
                smoke.run()
        self.assertIs(raised.exception, original)
        self.assertEqual(original.__notes__, [smoke.CLEANUP_UNVERIFIED])
