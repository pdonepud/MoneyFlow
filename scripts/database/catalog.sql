-- One deterministic row. No row contents, passwords or role settings leave PostgreSQL.
-- Use matching PostgreSQL versions, managed roles and deparser search paths.
WITH app AS (
  SELECT c.* FROM pg_catalog.pg_class c JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace
  WHERE n.nspname='public' AND c.relkind IN ('r','p')
), funcs AS (
  SELECT p.* FROM pg_catalog.pg_proc p JOIN pg_catalog.pg_namespace n ON n.oid=p.pronamespace
  WHERE n.nspname='public' AND p.prokind IN ('f','p')
), objects AS (
  SELECT 'table' AS kind, jsonb_build_array(relname, pg_get_userbyid(relowner),
    relrowsecurity, relforcerowsecurity) AS item FROM app
  UNION ALL
  SELECT 'table_acl', jsonb_build_array(relname, x.grantor::regrole::text,
    CASE WHEN x.grantee=0 THEN 'PUBLIC' ELSE pg_get_userbyid(x.grantee) END,
    x.privilege_type, x.is_grantable)
  FROM app CROSS JOIN LATERAL aclexplode(coalesce(relacl, acldefault('r',relowner))) x
  UNION ALL
  SELECT 'column', jsonb_build_array(c.relname, a.attname, format_type(a.atttypid,a.atttypmod),
    a.attnotnull, pg_get_expr(d.adbin,d.adrelid))
  FROM app c JOIN pg_attribute a ON a.attrelid=c.oid
  LEFT JOIN pg_attrdef d ON d.adrelid=c.oid AND d.adnum=a.attnum
  WHERE a.attnum>0 AND NOT a.attisdropped
  UNION ALL
  SELECT 'column_acl', jsonb_build_array(c.relname, a.attname, pg_get_userbyid(x.grantor),
    CASE WHEN x.grantee=0 THEN 'PUBLIC' ELSE pg_get_userbyid(x.grantee) END,
    x.privilege_type, x.is_grantable)
  FROM app c JOIN pg_attribute a ON a.attrelid=c.oid CROSS JOIN LATERAL aclexplode(a.attacl) x
  UNION ALL
  SELECT 'index', jsonb_build_array(c.relname,pg_get_indexdef(i.indexrelid),i.indisvalid,i.indisready)
  FROM app c JOIN pg_index i ON i.indrelid=c.oid
  UNION ALL
  SELECT 'view', jsonb_build_array(relname,relkind,pg_get_userbyid(relowner),reloptions,pg_get_viewdef(oid))
  FROM pg_class WHERE relnamespace='public'::regnamespace AND relkind IN ('v','m')
  UNION ALL
  SELECT 'view_acl', jsonb_build_array(relname,pg_get_userbyid(x.grantor),
    CASE WHEN x.grantee=0 THEN 'PUBLIC' ELSE pg_get_userbyid(x.grantee) END,x.privilege_type,x.is_grantable)
  FROM pg_class CROSS JOIN LATERAL aclexplode(coalesce(relacl,acldefault('r',relowner))) x
  WHERE relnamespace='public'::regnamespace AND relkind IN ('v','m')
  UNION ALL
  SELECT 'constraint', jsonb_build_array(c.relname,k.conname,pg_get_constraintdef(k.oid),k.convalidated)
  FROM app c JOIN pg_constraint k ON k.conrelid=c.oid
  UNION ALL
  SELECT 'policy', jsonb_build_array(tablename,policyname,permissive,roles,cmd,qual,with_check)
  FROM pg_policies WHERE schemaname='public'
  UNION ALL
  SELECT 'trigger', jsonb_build_array(c.relname,t.tgname,pg_get_triggerdef(t.oid),t.tgenabled)
  FROM app c JOIN pg_trigger t ON t.tgrelid=c.oid WHERE NOT t.tgisinternal
  UNION ALL
  SELECT 'function', jsonb_build_array(proname,pg_get_function_identity_arguments(oid),
    pg_get_userbyid(proowner),pg_get_functiondef(oid)) FROM funcs
  UNION ALL
  SELECT 'function_acl', jsonb_build_array(proname,pg_get_function_identity_arguments(oid),
    pg_get_userbyid(x.grantor), CASE WHEN x.grantee=0 THEN 'PUBLIC' ELSE pg_get_userbyid(x.grantee) END,
    x.privilege_type,x.is_grantable)
  FROM funcs CROSS JOIN LATERAL aclexplode(coalesce(proacl, acldefault('f',proowner))) x
  UNION ALL
  SELECT 'row_count', jsonb_build_array(n,total) FROM (VALUES
    ('auth.users',(SELECT count(*) FROM auth.users)),
    ('auth.identities',(SELECT count(*) FROM auth.identities)),
    ('paychecks',(SELECT count(*) FROM public.paychecks)),
    ('obligations',(SELECT count(*) FROM public.obligations)),
    ('budget_settings',(SELECT count(*) FROM public.budget_settings)),
    ('savings_goals',(SELECT count(*) FROM public.savings_goals)),
    ('savings_preferences',(SELECT count(*) FROM public.savings_preferences)),
    ('financing_scenarios',(SELECT count(*) FROM public.financing_scenarios)),
    ('advisor_usage',(SELECT count(*) FROM public.advisor_usage))) AS counts(n,total)
  UNION ALL
  SELECT 'schema_acl', jsonb_build_array(pg_get_userbyid(nspowner), pg_get_userbyid(x.grantor),
    CASE WHEN x.grantee=0 THEN 'PUBLIC' ELSE pg_get_userbyid(x.grantee) END,
    x.privilege_type,x.is_grantable)
  FROM pg_namespace CROSS JOIN LATERAL aclexplode(coalesce(nspacl,acldefault('n',nspowner))) x
  WHERE nspname='public'
  UNION ALL
  SELECT 'default_acl', jsonb_build_array(pg_get_userbyid(d.defaclrole),n.nspname,d.defaclobjtype,
    pg_get_userbyid(x.grantor),
    CASE WHEN x.grantee=0 THEN 'PUBLIC' ELSE pg_get_userbyid(x.grantee) END,
    x.privilege_type,x.is_grantable)
  FROM pg_default_acl d LEFT JOIN pg_namespace n ON n.oid=d.defaclnamespace
  LEFT JOIN LATERAL aclexplode(d.defaclacl) x ON true
  WHERE d.defaclnamespace=0 OR n.nspname='public'
  UNION ALL
  SELECT 'role', jsonb_build_array(rolname,rolsuper,rolinherit,rolcreaterole,rolcreatedb,
    rolcanlogin,rolreplication,rolbypassrls) FROM pg_roles
  UNION ALL
  SELECT 'membership', jsonb_build_array(pg_get_userbyid(roleid),pg_get_userbyid(member),
    pg_get_userbyid(grantor),admin_option,inherit_option,set_option) FROM pg_auth_members
)
SELECT encode(sha256(convert_to(jsonb_agg(jsonb_build_array(kind,item)
  ORDER BY kind COLLATE "C", item::text COLLATE "C")::text,'UTF8')),'hex') AS catalog_sha256
FROM objects
