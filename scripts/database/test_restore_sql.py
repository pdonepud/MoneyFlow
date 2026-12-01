"""Opt-in PostgreSQL transaction test using a cached image and synthetic Auth schema."""
import os
import time
import unittest
import uuid
from pathlib import Path

import backup_archive as archive
import recover
import secrets


@unittest.skipUnless(os.getenv("MONEYFLOW_TEST_POSTGRES") == "1", "Docker SQL integration not selected")
class RestoreSQLTests(unittest.TestCase):
    def test_reconcile_parity_rollback_and_nonempty_guard(self):
        image = "docker.io/library/postgres:17.12-bookworm@sha256:1eff563f6c868b9b433566e9f3cf6e5c79fbd3b95bf70ec7277d376cdbfc50d7"
        cid = recover.docker("run", "-d", "--pull=never", "--network=none",
                             "--name", "moneyflow-sql-test-" + uuid.uuid4().hex,
                             "-e", "POSTGRES_HOST_AUTH_METHOD=trust", image, capture=True)
        self.addCleanup(recover.docker, "rm", "-fv", cid)
        for _ in range(60):
            try:
                recover.docker("exec", cid, "pg_isready", "-U", "postgres")
                # The entrypoint starts and stops a temporary server before final startup.
                recover.docker("exec", cid, "pg_isready", "-h", "127.0.0.1", "-U", "postgres")
                break
            except archive.DrillError:
                time.sleep(1)
        else:
            self.fail("Disposable PostgreSQL did not start")
        command = ("exec", "-i", cid, "psql", "-XqAt", "-v", "ON_ERROR_STOP=1", "-U", "postgres")
        def query(sql, db="postgres"):
            return recover.docker(*command, "-d", db, "-c", sql, capture=True)

        query("CREATE ROLE anon; CREATE ROLE authenticated")
        query("CREATE DATABASE reference")
        baseline = """ALTER DEFAULT PRIVILEGES REVOKE EXECUTE ON FUNCTIONS FROM PUBLIC;
          CREATE SCHEMA auth;
          CREATE TABLE auth.users (id uuid PRIMARY KEY);
          CREATE TABLE auth.identities (id uuid PRIMARY KEY);
          CREATE FUNCTION auth.uid() RETURNS uuid LANGUAGE sql AS 'SELECT NULL::uuid';"""
        for db in ("postgres", "reference"):
            query(baseline, db)
        query("CREATE SCHEMA moneyflow_recovery")
        migrations = sorted((archive.ROOT / "supabase" / "migrations").glob("*.sql"))
        schema = "\n".join(p.read_text(encoding="utf-8") for p in migrations)
        query(schema, "reference")
        rows = """INSERT INTO auth.users VALUES ('00000000-0000-4000-8000-000000000001');
          INSERT INTO public.paychecks(user_id,received_on,amount_cents)
            SELECT id, DATE '2026-01-01',123 FROM auth.users;"""
        query(rows, "reference")
        parity = query((recover.HERE / "catalog.sql").read_text(), "reference")
        self.assertRegex(parity, r"^[0-9a-f]{64}$")
        with archive.private_temp() as tmp:
            stage = Path(tmp)
            (stage / "roles.sql").write_text("-- no custom roles\n")
            (stage / "schema.sql").write_text(schema, encoding="utf-8", newline="\n")
            (stage / "data.sql").write_text(rows + """
              GRANT SELECT ON public.paychecks TO anon;
              GRANT ALL ON public.advisor_usage TO authenticated;
              GRANT EXECUTE ON FUNCTION public.consume_advisor_quota() TO PUBLIC;""")
            def restore(expected):
                path = recover.transaction(stage, expected, secrets.token_hex(32))
                try:
                    with path.open("rb") as f:
                        recover.docker(*command, "-d", "postgres", "-f", "-", stdin=f)
                finally:
                    path.unlink()

            with self.assertRaises(archive.DrillError):
                restore("0"*64)
            self.assertEqual(query("SELECT count(*) FROM auth.users"), "0")
            self.assertEqual(query("SELECT to_regclass('public.paychecks') IS NULL"), "t")
            data = stage / "data.sql"
            clean = data.read_bytes()
            with data.open("ab") as out:
                out.write(b"\nGRANT TRUNCATE ON public.paychecks TO authenticated;\n")
            with self.assertRaises(archive.DrillError):
                restore(parity)
            self.assertEqual(query("SELECT count(*) FROM auth.users"), "0")
            data.write_bytes(clean)
            for ending in (b"\n\\q\n", b"\nCOMMIT;\n"):
                data.write_bytes(clean + ending)
                with self.assertRaises(archive.DrillError):
                    restore(parity)
                self.assertEqual(query("SELECT to_regclass('moneyflow_recovery.completed') IS NULL"), "t")
                if ending == b"\nCOMMIT;\n":
                    # Trusted SQL with an early COMMIT can persist changes. Never
                    # reuse such a target. Clean only this isolated test fixture.
                    query("DROP SCHEMA public CASCADE; CREATE SCHEMA public AUTHORIZATION pg_database_owner; "
                          "GRANT USAGE ON SCHEMA public TO PUBLIC; DELETE FROM auth.users")
            data.write_bytes(clean)
            restore(parity)
            self.assertEqual(query("SELECT sum(amount_cents) FROM public.paychecks"), "123")
            with self.assertRaises(archive.DrillError):
                restore(parity)
            self.assertEqual(query("SELECT count(*) FROM auth.users"), "1")
            contract = recover.contract_assertion()
            # Reference and target match even after drift. Both must independently fail.
            # A snapshot of counts and catalog metadata cannot detect this in-place update.
            catalog_sql = (recover.HERE / "catalog.sql").read_text()
            query("UPDATE public.paychecks SET amount_cents=456", "reference")
            self.assertEqual(query("SELECT sum(amount_cents) FROM public.paychecks", "reference"), "456")
            self.assertEqual(query(catalog_sql, "reference"), parity)
            for drift in (
                "DROP INDEX public.paychecks_user_received_idx",
                "CREATE VIEW public.extra_view AS SELECT 1 AS n; GRANT SELECT ON public.extra_view TO anon",
                "CREATE FUNCTION public.extra_api() RETURNS int LANGUAGE sql AS 'SELECT 1'; GRANT EXECUTE ON FUNCTION public.extra_api() TO authenticated",
                "ALTER TABLE public.savings_preferences DROP CONSTRAINT savings_preferences_owned_goal_fk",

                "GRANT TRUNCATE ON public.paychecks TO authenticated",
                "GRANT REFERENCES(note) ON public.paychecks TO authenticated",
                "GRANT SELECT(note) ON public.paychecks TO authenticated WITH GRANT OPTION",
                "ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT TRIGGER ON TABLES TO anon",
                "ALTER DEFAULT PRIVILEGES GRANT EXECUTE ON FUNCTIONS TO PUBLIC",
                "GRANT EXECUTE ON FUNCTION public.consume_advisor_quota() TO anon",
                "GRANT SELECT ON public.advisor_usage TO authenticated",
            ):
                for db in ("reference", "postgres"):
                    query("BEGIN; " + drift + "; ROLLBACK", db)
                    with self.subTest(drift=drift, db=db), self.assertRaises(archive.DrillError):
                        query("BEGIN; " + drift + "; " + contract + " ROLLBACK;", db)
            # Identical, unsafe ACLs really do have the same catalog fingerprint.
            for db in ("reference", "postgres"):
                query("GRANT MAINTAIN ON public.paychecks TO authenticated", db)
            catalog = (recover.HERE / "catalog.sql").read_text()
            self.assertEqual(query(catalog, "reference"), query(catalog))
            for db in ("reference", "postgres"):
                with self.assertRaises(archive.DrillError):
                    query(contract, db)
                query("REVOKE MAINTAIN ON public.paychecks FROM authenticated", db)
            for membership in ("WITH INHERIT TRUE", "WITH INHERIT FALSE, SET TRUE"):
                setup = ("BEGIN; CREATE ROLE quota_reader; GRANT SELECT ON public.advisor_usage TO quota_reader; "
                         "GRANT quota_reader TO authenticated " + membership + "; ")
                query(setup + "ROLLBACK")
                with self.subTest(membership=membership), self.assertRaises(archive.DrillError):
                    query(setup + contract + " ROLLBACK;")
            # Membership administration is independent of both inherited and assumable privileges.
            migration = (archive.ROOT / "supabase/migrations/202611250001_harden_finance_privileges.sql").read_text()
            for api in ("anon", "authenticated"):
                setup = (f"BEGIN; CREATE ROLE quota_reader; GRANT quota_reader TO {api} "
                         "WITH ADMIN TRUE, INHERIT FALSE, SET FALSE; ")
                self.assertEqual(query(setup + f"SELECT admin_option, inherit_option, set_option "
                    f"FROM pg_auth_members WHERE member='{api}'::regrole AND roleid='quota_reader'::regrole; ROLLBACK"),
                    "t|f|f")
                for gate in (contract, migration):
                    with self.subTest(api=api, gate="migration" if gate==migration else "contract"), self.assertRaises(archive.DrillError):
                        query(setup + gate + " ROLLBACK")

            # The reference and target may share the same unsafe state. Require an
            # independent failure even when both catalog hashes still agree.
            for drift in (
                "ALTER TABLE public.paychecks DISABLE TRIGGER ALL",
                "ALTER TABLE public.savings_preferences DISABLE TRIGGER ALL",
                """DO $fixture$ BEGIN EXECUTE (
                    SELECT format('ALTER TABLE %s ENABLE REPLICA TRIGGER %I', t.tgrelid::regclass, t.tgname)
                    FROM pg_trigger t JOIN pg_constraint k ON k.oid=t.tgconstraint
                    WHERE k.conname='savings_preferences_owned_goal_fk'
                      AND t.tgrelid='public.savings_goals'::regclass AND t.tgtype=9);
                    END $fixture$""",
                "ALTER TABLE auth.users DISABLE TRIGGER ALL",
                "ALTER TABLE public.advisor_usage DROP CONSTRAINT advisor_usage_window_kind_check",
                "ALTER TABLE public.advisor_usage DROP CONSTRAINT advisor_usage_request_count_check",
                "ALTER TABLE public.advisor_usage DROP CONSTRAINT advisor_usage_window_kind_check, "
                "ADD CONSTRAINT advisor_usage_window_kind_check CHECK (window_kind IN ('minute','day','week'))",
                "ALTER TABLE public.advisor_usage DROP CONSTRAINT advisor_usage_request_count_check, "
                "ADD CONSTRAINT advisor_usage_request_count_check CHECK (request_count >= -1)",
            ):
                with self.subTest(drift=drift):
                    results = []
                    for db in ("reference", "postgres"):
                        sql = "BEGIN; " + drift + "; " + catalog + "; " + (recover.HERE / "verify_permissions.sql").read_text() + "; ROLLBACK"
                        results.append(query(sql, db).splitlines())
                    self.assertEqual(results[0], results[1])
                    checksum, accepted = results[0]
                    self.assertRegex(checksum, r"^[0-9a-f]{64}$")
                    self.assertEqual(accepted, "f")
            query("CREATE POLICY extra ON public.advisor_usage FOR SELECT USING (true)")
            with self.assertRaises(archive.DrillError):
                query(recover.contract_assertion())
