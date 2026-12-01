-- A single read-only query shared by the exporter and restore transaction.
WITH app(name, tab) AS (
  SELECT name, format('public.%I',name)::regclass
  FROM unnest(ARRAY['paychecks','obligations','budget_settings','savings_goals',
                    'savings_preferences','financing_scenarios','advisor_usage']) name
), rpc AS (
  SELECT * FROM pg_proc WHERE oid='public.consume_advisor_quota()'::regprocedure
), owners AS (
  SELECT relowner AS owner FROM app JOIN pg_class ON oid=tab UNION SELECT proowner FROM rpc
), defaults AS (
  -- Global defaults replace acldefault; per-schema ACLs are additive.
  SELECT coalesce(d.defaclacl,acldefault(k.kind,o.owner)) AS acl
  FROM owners o CROSS JOIN (VALUES ('r'::"char"),('f'::"char")) k(kind)
  LEFT JOIN pg_default_acl d ON d.defaclrole=o.owner AND d.defaclnamespace=0 AND d.defaclobjtype=k.kind
  UNION ALL
  SELECT d.defaclacl FROM pg_default_acl d JOIN owners o ON o.owner=d.defaclrole
  WHERE d.defaclnamespace='public'::regnamespace AND d.defaclobjtype IN ('r','f')
), api AS (
  SELECT * FROM pg_roles WHERE rolname IN ('anon','authenticated')
), ownership_fk AS (
  SELECT k.* FROM pg_constraint k JOIN app ON app.tab=k.conrelid
  WHERE k.contype='f' AND ((k.confrelid='auth.users'::regclass
    AND pg_get_constraintdef(k.oid) LIKE 'FOREIGN KEY (user_id) REFERENCES auth.users(id) ON DELETE CASCADE%') OR
    (app.name='savings_preferences' AND k.conname='savings_preferences_owned_goal_fk'))
), quota_checks(name, expression, column_name) AS (
  VALUES ('advisor_usage_window_kind_check', $expr$(window_kind = ANY (ARRAY['minute'::text, 'day'::text]))$expr$, 'window_kind'),
         ('advisor_usage_request_count_check', '(request_count >= 0)', 'request_count')
), policies AS (
  SELECT tablename,policyname,permissive,roles,cmd,
         regexp_replace(lower(qual),'[()[:space:]]','','g') AS using_expr,
         regexp_replace(lower(with_check),'[()[:space:]]','','g') AS check_expr
  FROM pg_policies WHERE schemaname='public'
), owner_expr AS (
  SELECT ARRAY['user_id=selectauth.uid','user_id=selectauth.uidasuid'] AS forms
), owned_rows AS (
  SELECT user_id FROM public.paychecks UNION ALL SELECT user_id FROM public.obligations
  UNION ALL SELECT user_id FROM public.budget_settings UNION ALL SELECT user_id FROM public.savings_goals
  UNION ALL SELECT user_id FROM public.savings_preferences UNION ALL SELECT user_id FROM public.financing_scenarios
  UNION ALL SELECT user_id FROM public.advisor_usage
), expected_indexes(idx, definition) AS (
  VALUES ('savings_goals_user_id_id_idx','CREATE UNIQUE INDEX savings_goals_user_id_id_idx ON public.savings_goals USING btree (user_id, id)'),
    ('paychecks_user_received_idx','CREATE INDEX paychecks_user_received_idx ON public.paychecks USING btree (user_id, received_on DESC)'),
    ('obligations_user_idx','CREATE INDEX obligations_user_idx ON public.obligations USING btree (user_id)'),
    ('savings_goals_user_idx','CREATE INDEX savings_goals_user_idx ON public.savings_goals USING btree (user_id)')
), violations AS (
  SELECT 'role attributes' WHERE EXISTS (
    SELECT FROM api WHERE rolsuper OR rolbypassrls OR rolcreaterole OR rolcreatedb OR rolreplication OR rolcanlogin
      OR has_schema_privilege(oid,'public','CREATE'))
  UNION ALL SELECT 'role membership' WHERE EXISTS (
    SELECT FROM api CROSS JOIN pg_roles parent WHERE api.oid<>parent.oid AND
      (pg_has_role(api.oid,parent.oid,'USAGE') OR pg_has_role(api.oid,parent.oid,'SET')))
  UNION ALL SELECT 'role administration' FROM pg_auth_members m JOIN api ON api.oid=m.member
    WHERE m.admin_option
  UNION ALL SELECT 'defaults' WHERE EXISTS (
    SELECT FROM defaults CROSS JOIN LATERAL aclexplode(acl) x
    WHERE x.grantee IN (0,'anon'::regrole::oid,'authenticated'::regrole::oid))
  UNION ALL SELECT 'schema usage' WHERE NOT has_schema_privilege('authenticated','public','USAGE')
  UNION ALL SELECT 'ownership or RLS' FROM app JOIN pg_class ON oid=tab
    WHERE NOT relrowsecurity OR EXISTS (SELECT FROM api WHERE pg_has_role(api.oid,relowner,'MEMBER'))
  UNION ALL SELECT 'table privilege' FROM app CROSS JOIN api CROSS JOIN
    unnest(ARRAY['SELECT','INSERT','UPDATE','DELETE','TRUNCATE','REFERENCES','TRIGGER','MAINTAIN']) priv
    WHERE has_table_privilege(api.oid,tab,priv) IS DISTINCT FROM
      (api.rolname='authenticated' AND name<>'advisor_usage' AND priv IN ('SELECT','INSERT','UPDATE','DELETE'))
      OR has_table_privilege(api.oid,tab,priv || ' WITH GRANT OPTION')
  UNION ALL SELECT 'column privilege' FROM app CROSS JOIN api CROSS JOIN
    unnest(ARRAY['SELECT','INSERT','UPDATE','REFERENCES']) priv
    WHERE has_any_column_privilege(api.oid,tab,priv || ' WITH GRANT OPTION')
      OR ((api.rolname='anon' OR name='advisor_usage' OR priv='REFERENCES') AND has_any_column_privilege(api.oid,tab,priv))
  UNION ALL SELECT 'policy count' FROM app WHERE
    (SELECT count(*) FROM policies WHERE tablename=name) <> CASE WHEN name='advisor_usage' THEN 0 ELSE 4 END
  UNION ALL SELECT 'owner policy' FROM app CROSS JOIN unnest(ARRAY['SELECT','INSERT','UPDATE','DELETE']) op
    WHERE name<>'advisor_usage' AND NOT EXISTS (
      SELECT FROM policies CROSS JOIN owner_expr WHERE tablename=name AND policyname='owner_' || lower(op)
        AND cmd=op AND roles=ARRAY['authenticated']::name[] AND permissive='PERMISSIVE'
        AND CASE WHEN op='INSERT' THEN using_expr IS NULL ELSE using_expr=ANY(forms) END
        AND CASE WHEN op IN ('INSERT','UPDATE') THEN check_expr=ANY(forms) ELSE check_expr IS NULL END)
  UNION ALL SELECT 'constraints' FROM app WHERE
    NOT EXISTS (SELECT FROM pg_constraint WHERE conrelid=tab AND contype='p')
    OR NOT EXISTS (SELECT FROM ownership_fk WHERE conrelid=tab AND confrelid='auth.users'::regclass)
    OR EXISTS (SELECT FROM pg_constraint WHERE conrelid=tab AND NOT convalidated)
  UNION ALL SELECT 'account ownership' WHERE EXISTS (
    SELECT FROM owned_rows t WHERE NOT EXISTS (SELECT FROM auth.users u WHERE u.id=t.user_id))
  -- Each reviewed FK needs its internal check and action triggers on both sides.
  -- tgtype combines ROW (1) with INSERT (4), DELETE (8) or UPDATE (16), AFTER.
  UNION ALL SELECT 'ownership FK enforcement' FROM ownership_fk fk CROSS JOIN LATERAL (VALUES
    (fk.conrelid, 5, 'pg_catalog."RI_FKey_check_ins"()'::regprocedure),
    (fk.conrelid, 17, 'pg_catalog."RI_FKey_check_upd"()'::regprocedure),
    (fk.confrelid, 17, 'pg_catalog."RI_FKey_noaction_upd"()'::regprocedure),
    (fk.confrelid, 9, CASE WHEN fk.confdeltype='n' THEN 'pg_catalog."RI_FKey_setnull_del"()'::regprocedure
                          ELSE 'pg_catalog."RI_FKey_cascade_del"()'::regprocedure END)
  ) required(rel, event_type, handler)
  WHERE NOT EXISTS (SELECT FROM pg_trigger t WHERE t.tgconstraint=fk.oid AND t.tgisinternal
    AND t.tgrelid=required.rel AND t.tgtype=required.event_type AND t.tgfoid=required.handler
    AND t.tgenabled IN ('O','A'))
  UNION ALL SELECT 'advisor quota constraint' FROM quota_checks q WHERE NOT EXISTS (
    SELECT FROM pg_constraint k JOIN pg_attribute a ON a.attrelid=k.conrelid AND a.attname=q.column_name
    WHERE k.conrelid='public.advisor_usage'::regclass AND k.conname=q.name AND k.contype='c'
      AND k.convalidated AND NOT k.connoinherit AND k.conkey=ARRAY[a.attnum]
      AND a.attnotnull AND pg_get_expr(k.conbin,k.conrelid)=q.expression)
  UNION ALL SELECT 'application index' FROM expected_indexes e WHERE NOT EXISTS (
    SELECT FROM pg_index i WHERE i.indexrelid=to_regclass('public.' || e.idx) AND indisvalid AND indisready
      AND pg_get_indexdef(i.indexrelid)=e.definition)
  UNION ALL SELECT 'unexpected API relation' FROM pg_class c CROSS JOIN api
    WHERE c.relnamespace='public'::regnamespace AND c.relkind IN ('r','p','f','v','m') AND c.oid NOT IN (SELECT tab FROM app) AND
      (has_table_privilege(api.oid,c.oid,'SELECT,INSERT,UPDATE,DELETE')
       OR has_any_column_privilege(api.oid,c.oid,'SELECT,INSERT,UPDATE'))
  UNION ALL SELECT 'unexpected API RPC' FROM pg_proc f CROSS JOIN api
    WHERE f.pronamespace='public'::regnamespace AND f.prokind IN ('f','p')
      AND f.oid<>(SELECT oid FROM rpc) AND has_function_privilege(api.oid,f.oid,'EXECUTE')
  UNION ALL SELECT 'primary key columns' FROM app WHERE NOT EXISTS (
    SELECT FROM pg_constraint k WHERE k.conrelid=tab AND k.contype='p' AND NOT k.condeferrable
      AND ARRAY(SELECT a.attname::text FROM unnest(k.conkey) WITH ORDINALITY u(n,ord)
                JOIN pg_attribute a ON a.attrelid=tab AND a.attnum=u.n ORDER BY u.ord)
        = CASE WHEN name='advisor_usage' THEN ARRAY['user_id','window_kind','window_start']
               WHEN name IN ('paychecks','obligations','savings_goals') THEN ARRAY['id'] ELSE ARRAY['user_id'] END)
  UNION ALL SELECT 'goal ownership' WHERE NOT EXISTS (
    SELECT FROM pg_constraint WHERE conrelid='public.savings_preferences'::regclass AND contype='f'
      AND conname='savings_preferences_owned_goal_fk' AND confrelid='public.savings_goals'::regclass
      AND convalidated AND NOT condeferrable AND confdeltype='n' AND confupdtype='a' AND confmatchtype='s'
      AND conkey=ARRAY[(SELECT attnum FROM pg_attribute WHERE attrelid=conrelid AND attname='user_id'),
                       (SELECT attnum FROM pg_attribute WHERE attrelid=conrelid AND attname='priority_goal_id')]
      AND confkey=ARRAY[(SELECT attnum FROM pg_attribute WHERE attrelid=confrelid AND attname='user_id'),
                        (SELECT attnum FROM pg_attribute WHERE attrelid=confrelid AND attname='id')]
      AND confdelsetcols=ARRAY[(SELECT attnum FROM pg_attribute WHERE attrelid=conrelid AND attname='priority_goal_id')])
    OR EXISTS (SELECT FROM public.savings_preferences p WHERE p.priority_goal_id IS NOT NULL
      AND NOT EXISTS (SELECT FROM public.savings_goals g WHERE (g.user_id,g.id)=(p.user_id,p.priority_goal_id)))
  UNION ALL SELECT 'advisor RPC' FROM rpc WHERE proowner <> 'postgres'::regrole OR NOT prosecdef OR proretset OR prorettype<>'boolean'::regtype
    OR proconfig IS DISTINCT FROM ARRAY['search_path=""'] OR prolang<>(SELECT oid FROM pg_language WHERE lanname='plpgsql')
    OR EXISTS (SELECT FROM api WHERE pg_has_role(api.oid,proowner,'MEMBER')
      OR has_function_privilege(api.oid,rpc.oid,'EXECUTE') IS DISTINCT FROM (rolname='authenticated')
      OR has_function_privilege(api.oid,rpc.oid,'EXECUTE WITH GRANT OPTION'))
    -- Reviewed LF-normalized function body from 202611180001_advisor_rate_limits.sql.
    OR encode(sha256(convert_to(replace(prosrc,chr(13)||chr(10),chr(10)), 'UTF8')),'hex')
       <> '704e0271588cbe950895ca8e496a9efa4ff3a2e470a647abd2568ca4bc684947'
)
SELECT NOT EXISTS (SELECT FROM violations) AS contract_ok
