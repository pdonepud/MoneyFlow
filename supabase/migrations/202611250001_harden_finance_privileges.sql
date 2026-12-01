-- Proposed forward migration. Approve the DDL-owner/default-grant inventory first.
-- Scope is the reviewed postgres-owned application objects. Never cascade a revoke.
DO $migration$
DECLARE
  t regclass;
  col name;
BEGIN
  IF EXISTS (SELECT FROM pg_roles api CROSS JOIN pg_roles parent
      WHERE api.rolname IN ('anon','authenticated') AND parent.oid<>api.oid
        AND (pg_has_role(api.oid,parent.oid,'USAGE') OR pg_has_role(api.oid,parent.oid,'SET')))
     OR EXISTS (SELECT FROM pg_auth_members
       WHERE member IN ('anon'::regrole,'authenticated'::regrole) AND admin_option) THEN
    RAISE EXCEPTION 'Review API role memberships before applying this migration';
  END IF;
  IF (SELECT proowner FROM pg_proc WHERE oid='public.consume_advisor_quota()'::regprocedure)
       <> 'postgres'::regrole THEN
    RAISE EXCEPTION 'Unexpected application function owner';
  END IF;
  FOREACH t IN ARRAY ARRAY['public.paychecks'::regclass,'public.obligations'::regclass,
    'public.budget_settings'::regclass,'public.savings_goals'::regclass,'public.savings_preferences'::regclass,
    'public.financing_scenarios'::regclass,'public.advisor_usage'::regclass]
  LOOP
    IF (SELECT relowner FROM pg_class WHERE oid=t) <> 'postgres'::regrole THEN
      RAISE EXCEPTION 'Unexpected application table owner';
    END IF;
    EXECUTE format('REVOKE ALL ON TABLE %s FROM PUBLIC, anon, authenticated', t);
    FOR col IN SELECT attname FROM pg_attribute WHERE attrelid=t AND attnum>0 AND NOT attisdropped AND attacl IS NOT NULL LOOP
      EXECUTE format('REVOKE ALL (%I) ON TABLE %s FROM PUBLIC, anon, authenticated', col, t);
    END LOOP;
    IF t <> 'public.advisor_usage'::regclass THEN
      EXECUTE format('GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE %s TO authenticated', t);
    END IF;
  END LOOP;
  REVOKE ALL ON FUNCTION public.consume_advisor_quota() FROM PUBLIC, anon, authenticated;
  GRANT EXECUTE ON FUNCTION public.consume_advisor_quota() TO authenticated;
  REVOKE CREATE ON SCHEMA public FROM PUBLIC, anon, authenticated;
  ALTER DEFAULT PRIVILEGES FOR ROLE postgres REVOKE ALL ON TABLES FROM PUBLIC, anon, authenticated;
  ALTER DEFAULT PRIVILEGES FOR ROLE postgres IN SCHEMA public REVOKE ALL ON TABLES FROM PUBLIC, anon, authenticated;
  ALTER DEFAULT PRIVILEGES FOR ROLE postgres REVOKE ALL ON FUNCTIONS FROM PUBLIC, anon, authenticated;
  ALTER DEFAULT PRIVILEGES FOR ROLE postgres IN SCHEMA public REVOKE ALL ON FUNCTIONS FROM PUBLIC, anon, authenticated;
END
$migration$;
