import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import probe


class NativeProbeTests(unittest.TestCase):
    def test_reviewed_order_and_hashes(self):
        plans = probe.build_plans()
        self.assertEqual([p.kind for p in plans], list(probe.ORDER))
        for p in plans:
            self.assertEqual(probe.sha(p.script.encode()), probe.HASHES[p.kind])

    def test_exact_synthetic_target_and_no_credentials(self):
        for p in probe.build_plans():
            env = dict(p.env)
            self.assertEqual({k: env[k] for k in probe.ENDPOINT}, probe.ENDPOINT)
            self.assertNotIn("PGPASSWORD", env)
            self.assertNotIn("SUPABASE_ACCESS_TOKEN", env)

    def test_unchanged_exclusions(self):
        data = dict(probe.build_plans()[2].env)
        self.assertIn('"storage"."buckets_vectors"', data["EXTRA_FLAGS"])
        self.assertIn('"storage"."vector_indexes"', data["EXTRA_FLAGS"])
        self.assertIn("auth.schema_migrations", probe.build_plans()[2].script)

    def test_script_tampering_fails(self):
        with tempfile.TemporaryDirectory() as t:
            path = Path(t) / "fixture.json"
            doc = json.loads((probe.ROOT / "supabase-3.4.0-dump.json").read_text())
            doc["scripts"]["data"] += "\n# changed"
            path.write_text(json.dumps(doc))
            with self.assertRaises(probe.ProbeError):
                probe.build_plans(fixture_path=path)

    def test_option_tampering_fails(self):
        with tempfile.TemporaryDirectory() as t:
            path = Path(t) / "options.json"
            doc = json.loads((probe.ROOT / "reviewed-options.json").read_text())
            doc["data"]["options"]["PGHOST"] = "example.invalid"
            path.write_text(json.dumps(doc))
            with self.assertRaises(probe.ProbeError):
                probe.build_plans(options_path=path)

    def test_no_inherited_credentials(self):
        with patch.dict(os.environ, {"PGPASSWORD": "synthetic-decoy", "AWS_SECRET_ACCESS_KEY": "decoy",
                                     "SUPABASE_ACCESS_TOKEN": "decoy", "PYTHONPATH": "decoy"}):
            self.assertLessEqual(set(probe.child_env()), {"SystemRoot", "LC_ALL"})

    def test_end_to_end_double(self):
        report = probe.run_probe()
        self.assertEqual([r["kind"] for r in report["witnesses"]], list(probe.ORDER))
        self.assertEqual(report["live_postgres"], "not-run")
        self.assertFalse(report["production_qualified"])

    def test_double_rejects_changed_target(self):
        plan = probe.build_plans()[0]
        env = {**dict(plan.env), "PGHOST": "example.invalid"}
        with self.assertRaises(probe.ProbeError):
            probe.invoke_double(probe.Plan(plan.kind, plan.script, tuple(sorted(env.items()))))

    def test_stops_after_invalid_witness(self):
        calls = []
        def execute(plan):
            calls.append(plan.kind)
            return b'{"synthetic_only":true}'
        with self.assertRaises(probe.ProbeError):
            probe.run_probe(execute)
        self.assertEqual(calls, ["role"])

    def test_partial_probe_cannot_complete(self):
        calls = []
        def execute(plan):
            calls.append(plan.kind)
            if plan.kind == "schema":
                raise probe.ProbeError("simulated failure")
            return probe.invoke_double(plan)
        with self.assertRaises(probe.ProbeError):
            probe.run_probe(execute)
        self.assertEqual(calls, ["role", "schema"])


if __name__ == "__main__":
    unittest.main()
