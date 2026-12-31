"""Offline checks. No tests modify kernel policy or crash a process."""
from pathlib import Path
import tempfile
import os
import signal
import subprocess
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import patch, Mock

import core_policy as core


class CorePolicyTests(unittest.TestCase):
    def test_only_known_patterns_are_classified(self):
        for value, expected in (
            ("core", "ordinary"),
            ("|/usr/share/apport/apport %p %s %c %d %P %E", "known_pipe"),
            ("|/usr/lib/systemd/systemd-coredump %P %u %g %s %t %c %h", "known_pipe"),
            ("|/unknown/apport %P", "unsupported"),
            ("|/usr/share/apport/apport --arbitrary", "unsupported"),
            ("@/run/systemd/coredump", "unsupported"),
            ("core.%p", "unsupported"),
            ("", "unsupported"),
        ):
            with self.subTest(value=value):
                self.assertEqual(core.core_class(value), expected)

    def test_no_write_on_policy_writer_or_crash_kernel_drift(self):
        for changed in ("pattern", "writers", "crash_kernel"):
            with self.subTest(changed=changed):
                pattern = Mock()
                crash_kernel = Mock()
                crash_kernel.read_text.return_value = "1\n" if changed == "crash_kernel" else "0\n"
                with patch.object(core, "PATTERN", pattern), patch.object(core, "CRASH_KERNEL", crash_kernel), \
                     patch.object(core, "core_value", return_value="core" if changed == "pattern" else "old"), \
                     patch.object(core, "writer_state", return_value={"new"} if changed == "writers" else {"same"}):
                    with self.assertRaisesRegex(core.Rejected, "policy_changed_before_write"):
                        core.configure_policy("old", None, {"same"})
                    pattern.write_text.assert_not_called()

    def test_policy_write_requires_readback_and_current_core_needs_no_write(self):
        for old in ("core", "|/usr/share/apport/apport %p"):
            with self.subTest(old=old), tempfile.TemporaryDirectory() as tmp:
                pattern = Path(tmp) / "pattern"
                crash = Path(tmp) / "crash"
                crash.write_text("0\n")
                pattern.write_text(old + "\n")
                with patch.object(core, "PATTERN", pattern), patch.object(core, "CRASH_KERNEL", crash), \
                     patch.object(core, "writer_state", return_value=set()):
                    core.configure_policy(old, None, set())
                    self.assertEqual(pattern.read_text(), "core\n")
                    pattern.write_text("@/run/collector\n")
                    with self.assertRaisesRegex(core.Rejected, "policy_drift"):
                        core.live_policy()

    def test_writer_activation_and_unresolved_owner_are_rejected(self):
        def properties(unit, *keys):
            values = dict(LoadState="not-found", ActiveState="inactive", UnitFileState="",
                          SubState="dead", Triggers="", TriggeredBy="")
            if unit == "systemd-sysctl.service":
                values.update(LoadState="loaded", SubState="exited")
            if unit == "apport.service":
                values.update(LoadState="masked", UnitFileState="masked", TriggeredBy="custom.path")
            if unit == "custom.path":
                values.update(LoadState="loaded", UnitFileState="enabled")
            return {key: values[key] for key in keys}

        with patch.object(core, "unit_properties", side_effect=properties), patch.object(core, "command", return_value=""):
            with self.assertRaisesRegex(core.Rejected, "policy_writer_may_activate"):
                core.writer_state("apport.service")

    def test_disabled_writer_and_unmasked_live_owner_are_rejected(self):
        def properties(unit, *keys):
            values = dict(LoadState="not-found", ActiveState="inactive", UnitFileState="",
                          SubState="dead", Triggers="", TriggeredBy="")
            if unit in {"systemd-sysctl.service", "custom-coredump.timer"}:
                values.update(LoadState="loaded", UnitFileState="disabled")
            return {key: values[key] for key in keys}

        for listing, error in (("custom-coredump.timer disabled", "policy_writer_may_activate"),
                               ("", "live_collector_owner_not_attested")):
            with self.subTest(listing=listing), patch.object(core, "unit_properties", side_effect=properties), \
                 patch.object(core, "command", side_effect=[listing, "", ""]):
                with self.assertRaisesRegex(core.Rejected, error):
                    core.writer_state("apport.service")

    def test_process_boundary_includes_cgroups_and_reparented_runtime_helpers(self):
        rows = {1: ("systemd", 0, "1"), 50: ("Runner.Worker", 1, "50"),
                51: ("bash", 50, "51"), 52: ("python3", 51, "52"),
                60: ("dockerd", 1, "60"), 61: ("containerd", 1, "61"),
                62: ("containerd-shim", 1, "62"), 63: ("helper", 1, "63")}
        for bad_pid in (None, 62, 63):
            def read(path):
                hard = "unlimited" if int(path.parent.name) == bad_pid else "0"
                return f"Max core file size          0          {hard}        bytes\n"

            def identity(unit, _):
                pid = {"docker.service": 60, "containerd.service": 61}[unit]
                return pid, str(pid), f"/{unit}"

            members = {"/worker.service": {50, 51, 52}, "/docker.service": {60, 63}, "/containerd.service": {61}}
            with self.subTest(bad_pid=bad_pid), patch.object(core, "processes", return_value=rows), \
                 patch.object(core.os, "getpid", return_value=52), patch.object(core, "service_identity", side_effect=identity), \
                 patch.object(core, "group_members", side_effect=members.__getitem__), \
                 patch.object(core, "cgroup", return_value="/worker.service"), patch.object(Path, "read_text", read):
                if bad_pid:
                    with self.assertRaisesRegex(core.Rejected, "effective_core_limit_nonzero"):
                        core.process_boundary()
                else:
                    self.assertEqual(core.process_boundary(), {(50, "50"), (60, "60"), (61, "61")})

    def test_inventory_rejects_endpoint_replacement_even_with_equal_ids(self):
        with patch.object(core, "docker_endpoint", side_effect=[("initial",), ("replacement",)]),              patch.object(core, "command", return_value=""):
            with self.assertRaisesRegex(core.Rejected, "docker_endpoint_changed"):
                core.inventory(("initial",))

    def test_trace_stats_reject_loss_and_missing_coverage(self):
        with tempfile.TemporaryDirectory() as tmp:
            instance = Path(tmp)
            cpu = instance / "per_cpu" / "cpu0"
            cpu.mkdir(parents=True)
            stats = cpu / "stats"
            stats.write_text("entries: 2\noverrun: 0\ncommit overrun: 0\ndropped events: 0\n")
            self.assertEqual(core.event_count(instance, {0}), 2)
            with self.assertRaisesRegex(core.Rejected, "trace_cpu_coverage_unknown"):
                core.event_count(instance, {0, 1})
            stats.write_text("entries: 2\noverrun: 1\ncommit overrun: 0\ndropped events: 0\n")
            with self.assertRaisesRegex(core.Rejected, "trace_loss_or_unreadable"):
                core.event_count(instance, {0})

    def test_trace_rejects_mask_filter_trigger_and_state_changes(self):
        settings = {
            "tracing_cpumask": "00000003", "tracing_on": "1", "current_tracer": "nop",
            "set_event": "sched:sched_process_exec", "set_event_pid": "", "set_event_notrace_pid": "",
            f"{core.EVENT}/enable": "1",
            f"{core.EVENT}/filter": "none", f"{core.EVENT}/trigger": "# Available triggers",
        }
        for name, bad in (("tracing_cpumask", "00000001"), (f"{core.EVENT}/filter", "pid == 10"),
                          (f"{core.EVENT}/trigger", "traceoff:1"), ("tracing_on", "0"),
                          ("set_event", "sched:sched_process_exec sched:sched_switch")):
            with self.subTest(name=name), tempfile.TemporaryDirectory() as directory:
                instance = Path(directory)
                (instance / core.EVENT).mkdir(parents=True)
                for file, value in settings.items():
                    (instance / file).write_text(value + "\n")
                with patch.object(core, "online_cpus", return_value={0, 1}), patch.object(core, "event_count", return_value=0):
                    self.assertEqual(core.trace_state(instance, {0, 1}, True), 0)
                    (instance / name).write_text(bad + "\n")
                    with self.assertRaises(core.Rejected):
                        core.trace_state(instance, {0, 1}, True)

    def test_instance_pid_filters_must_be_empty_and_readable(self):
        for active in (False, True):
            for control in ("set_event_pid", "set_event_notrace_pid"):
                for value, error in (("42\n", "trace_pid_filters_restricted"),
                                     (PermissionError(), "trace_pid_filters_unverifiable"),
                                     (FileNotFoundError(), "trace_pid_filters_unverifiable")):
                    with self.subTest(active=active, control=control, error=error):
                        settings = {
                            "tracing_cpumask": "1", "tracing_on": str(int(active)), "current_tracer": "nop",
                            "set_event": "sched:sched_process_exec", "set_event_pid": "", "set_event_notrace_pid": "",
                            "enable": "1", "filter": "none", "trigger": "# Available triggers",
                        }
                        settings[control] = value

                        def read(path):
                            result = settings[path.name]
                            if isinstance(result, OSError):
                                raise result
                            return result

                        with patch.object(Path, "read_text", read), patch.object(core, "online_cpus", return_value={0}):
                            with self.assertRaisesRegex(core.Rejected, error):
                                core.trace_state(Path("/fixture"), {0}, active)

    def test_prearm_trace_failure_does_not_release_arm(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(core, "live_policy"),              patch.object(core, "trace_state", return_value=1), patch.object(core.os, "write") as write:
            instance = Path(directory)
            with self.assertRaisesRegex(core.Rejected, "unexpected_exec"):
                core.trace_probe(instance, {0}, instance, Mock())
            write.assert_not_called()
            self.assertEqual((instance / "tracing_on").read_text(), "0")

    def test_kernel_dump_flag_is_rejected_even_if_signal_matches(self):
        child = Mock(pid=123)
        child.poll.return_value = None
        with tempfile.TemporaryDirectory() as directory, patch.object(core, "live_policy"),              patch.object(core, "trace_state", return_value=0), patch.object(core.os, "write", return_value=1),              patch.object(core.os, "waitid", return_value=SimpleNamespace(si_code=os.CLD_DUMPED, si_status=signal.SIGABRT)):
            instance = Path(directory)
            with self.assertRaisesRegex(core.Rejected, "crash_probe_inconclusive"):
                core.trace_probe(instance, {0}, instance, child)
            self.assertEqual((instance / "tracing_on").read_text(), "0")

    def test_cancel_after_helper_start_cleans_resources_without_arming(self):
        with tempfile.TemporaryDirectory() as tmp:
            paths = core.Resources(Path(tmp) / "workspace", Path(tmp) / "instance")
            child = Mock()
            with patch.object(core.Resources, "mount_token", return_value="token"), \
                 patch.object(core.os, "chown"), patch.object(core.subprocess, "Popen", return_value=child) as spawn, \
                 patch.object(core, "await_ready", side_effect=core.Rejected("interrupted")), \
                 patch.object(core, "reap") as reap, patch.object(core, "remove_trace", side_effect=Path.rmdir), \
                 patch.object(core, "calibrate_trace"), patch.object(core, "crash_files"), \
                 patch.object(core, "journal_cursor"), patch.object(core, "process_boundary", return_value=set()), \
                 patch.object(core, "trace_probe") as probe, patch.object(core, "configure_policy") as configure:
                with self.assertRaisesRegex(core.Rejected, "interrupted"):
                    core.run_probe(paths, "core", None, {}, set(), "token")
                configure.assert_called_once_with("core", None, {})
                probe.assert_not_called()
                reap.assert_called_once_with(child)
                self.assertFalse(paths.root.exists() or paths.trace.exists())
                args, kwargs = spawn.call_args
                self.assertEqual(args[0][:2], ["/usr/bin/python3", "-IBS"])
                self.assertEqual(args[0][3], "helper")
                self.assertTrue(kwargs["close_fds"])
                self.assertEqual(kwargs["env"], core.PROBE_ENV)
                self.assertEqual((kwargs["user"], kwargs["group"], kwargs["extra_groups"]),
                                 (core.PROBE_UID, core.PROBE_UID, []))

    def test_reap_timeout_is_reported_unverified(self):
        child = Mock()
        child.poll.return_value = None
        child.wait.side_effect = subprocess.TimeoutExpired("probe", 2)
        with self.assertRaisesRegex(core.Rejected, "probe_cleanup_unverified"):
            core.reap(child)
        child.kill.assert_called_once()
        child.wait.assert_called_once_with(timeout=2)
        child.stdin.close.assert_called_once()

    def test_invalid_invocation_logs_only_a_fixed_reason(self):
        script = Path(core.__file__)
        result = subprocess.run([sys.executable, "-IBS", script, "verify", "disposable-marker", "1", "f"*64],
                                capture_output=True, text=True, timeout=4)
        self.assertEqual(result.returncode, 1)
        self.assertEqual(result.stdout, "qualification blocked: invalid_run_identity\n")
        self.assertEqual(result.stderr, "")

    def test_real_pipe_rejects_unready_process_and_reaps_it(self):
        child = subprocess.Popen([sys.executable, "-IBS", "-c",
                                  "import os; os.write(1, b'X'); os.read(0, 1)"],
                                 stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                 close_fds=True, env=core.PROBE_ENV)
        try:
            with self.assertRaisesRegex(core.Rejected, "probe_not_ready"):
                core.await_ready(child)
        finally:
            core.reap(child)
        self.assertIsNotNone(child.returncode)

    def test_independent_cleanup_check_rejects_owned_witness(self):
        with tempfile.TemporaryDirectory() as tmp:
            paths = core.Resources(Path(tmp) / "workspace", Path(tmp) / "instance")
            paths.trace.mkdir()
            with patch.object(core.Resources, "mount_token", return_value="token"):
                with self.assertRaisesRegex(core.Rejected, "owned_cleanup_unverified"):
                    paths.verify_absence("token")

    def test_absence_checks_reject_lstat_errors(self):
        paths = core.Resources(Path("/fixture/workspace"), Path("/fixture/instance"))
        for error in (PermissionError(), OSError()):
            with self.subTest(error=type(error)), patch.object(core.Resources, "mount_token", return_value="token"), \
                 patch.object(Path, "lstat", side_effect=[FileNotFoundError(), error]), \
                 patch.object(core, "probe_uid_idle") as idle:
                with self.assertRaisesRegex(core.Rejected, "owned_cleanup_unverified"):
                    paths.verify_absence("token")
                idle.assert_not_called()
        with patch.object(core.Resources, "mount_token", return_value="token"), \
             patch.object(Path, "lstat", side_effect=FileNotFoundError), \
             patch.object(core, "probe_uid_idle", side_effect=PermissionError):
            with self.assertRaisesRegex(core.Rejected, "owned_cleanup_unverified"):
                paths.verify_absence("token")

    def test_absence_requires_the_same_visible_mount_before_and_after(self):
        paths = core.Resources(Path("/fixture/workspace"), Path("/fixture/instance"))
        for evidence in ([FileNotFoundError()], ["replacement"], ["token", "replacement"], ["token", PermissionError()]):
            with self.subTest(evidence=evidence), patch.object(core.Resources, "mount_token", side_effect=evidence), \
                 patch.object(Path, "lstat", side_effect=FileNotFoundError), patch.object(core, "probe_uid_idle"):
                with self.assertRaisesRegex(core.Rejected, "resource_mounts_cleanup_unverified"):
                    paths.verify_absence("token")
        with patch.object(core.Resources, "mount_token", return_value="token"), \
             patch.object(Path, "lstat", side_effect=FileNotFoundError), patch.object(core, "probe_uid_idle"):
            paths.verify_absence("token")

    def test_mount_identity_requires_unique_id_support(self):
        statx = Mock(return_value=0)
        with tempfile.TemporaryDirectory() as tmp, patch.object(core.os, "fstat",
                return_value=SimpleNamespace(st_uid=0, st_mode=0o700)), \
             patch.object(core.ctypes, "CDLL", return_value=SimpleNamespace(statx=statx)):
            with self.assertRaisesRegex(core.Rejected, "unique_mount_identity_unavailable"):
                core.directory_identity(Path(tmp))
        self.assertEqual(core.ctypes.sizeof(core.MountStat), 256)
        self.assertEqual(core.MountStat.mount_id.offset, 144)

    @staticmethod
    def workflow_shell(step):
        text = (Path(__file__).resolve().parents[1] / "workflows/disposable-core-policy-qualification.yml").read_text()
        section = text.split(f"      - name: {step}\n", 1)[1].split("        run: |\n", 1)[1]
        body = []
        for line in section.splitlines():
            if not line.startswith("          "):
                break
            body.append(line[10:])
        return "\n".join(body) + "\n"

    def test_dispatch_mismatch_is_rejected_by_shell_before_checkout(self):
        script = self.workflow_shell("Verify dispatch before checkout")
        sha = "a"*40
        env = dict(PATH="/usr/bin:/bin", GITHUB_REPOSITORY="pdonepud/MoneyFlow",
                   GITHUB_EVENT_NAME="workflow_dispatch", GITHUB_REF="refs/heads/feature/disposable-sealed-backup-acceptance",
                   GITHUB_SHA=sha, REVIEWED_SHA=sha)
        workflow = (Path(__file__).resolve().parents[1] / "workflows/disposable-core-policy-qualification.yml").read_text()
        self.assertLess(workflow.index("Verify dispatch before checkout"), workflow.index("uses: actions/checkout"))
        self.assertNotIn("inputs.reviewed_sha", workflow.split("    runs-on:", 1)[0])
        for changed in ({}, {"REVIEWED_SHA": "b"*40}, {"REVIEWED_SHA": "opaque-input"},
                        {"GITHUB_REF": "refs/tags/feature/disposable-sealed-backup-acceptance"},
                        {"GITHUB_REPOSITORY": "other/MoneyFlow"}, {"GITHUB_EVENT_NAME": "push"}):
            with self.subTest(changed=changed):
                result = subprocess.run(["bash", "-c", script], env=env | changed, text=True, capture_output=True, timeout=4)
                self.assertEqual(result.returncode, int(bool(changed)))
                self.assertEqual(result.stdout, "qualification blocked: dispatch_identity_mismatch\n" if changed else "")

    def test_success_requires_both_actual_step_outcomes(self):
        script = self.workflow_shell("Require complete qualification evidence")
        for qualify, cleanup in (("success", "success"), ("success", "skipped"), ("success", "failure"),
                                 ("success", ""), ("failure", "success"), ("cancelled", "success")):
            with self.subTest(qualify=qualify, cleanup=cleanup):
                result = subprocess.run(["bash", "-c", script],
                                        env=dict(PATH="/usr/bin:/bin", QUALIFICATION_OUTCOME=qualify, CLEANUP_OUTCOME=cleanup),
                                        text=True, capture_output=True, timeout=4)
                accepted = qualify == cleanup == "success"
                self.assertEqual(result.returncode, 0 if accepted else 1)
                self.assertEqual(result.stdout, "qualification and independent cleanup verified\n" if accepted else
                                 "qualification blocked: incomplete_qualification_or_cleanup\n")


if __name__ == "__main__":
    unittest.main()
