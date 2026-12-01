-- Run after data load, with triggers enabled again, in the restoration transaction.
DO $$
DECLARE t text;
BEGIN
  FOREACH t IN ARRAY ARRAY['paychecks','obligations','budget_settings',
                           'savings_goals','savings_preferences','financing_scenarios']
  LOOP
    -- Preserve other source grants. Exact ACL comparison catches target-only defaults.
    EXECUTE format('REVOKE ALL ON public.%I FROM PUBLIC, anon', t);
    EXECUTE format('GRANT SELECT, INSERT, UPDATE, DELETE ON public.%I TO authenticated', t);
  END LOOP;
END $$;

REVOKE ALL ON public.advisor_usage FROM PUBLIC, anon, authenticated;
REVOKE ALL ON FUNCTION public.consume_advisor_quota() FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.consume_advisor_quota() TO authenticated;
