#!/usr/bin/env bash
# Test double for a hosted database. All output is fixed synthetic data.
set -euo pipefail
if [[ "$*" == --version ]]; then echo 3.4.0; exit 0; fi
[[ "$1" == db && " $* " == *" --remote=aaaaaaaaaaaaaaaaaaaa "* ]]
case "$2" in
  query)
    case "$*" in
      *verify_permissions.sql*) echo '[{"contract_ok":true}]' ;;
      *catalog.sql*) printf '[{"catalog_sha256":"%064d"}]\n' 0 ;;
      *) exit 2 ;;
    esac ;;
  dump)
    case " $* " in
      *' --role-only '*) export RESERVED_ROLES=synthetic; mode=RESERVED_ROLES ;;
      *' --data-only '*) export INCLUDED_SCHEMAS=synthetic; mode=INCLUDED_SCHEMAS ;;
      *) export EXCLUDED_SCHEMAS=synthetic; mode=EXCLUDED_SCHEMAS ;;
    esac
    export PGPASSWORD="$SUPABASE_DB_PASSWORD"
    exec docker run --rm -e PGPASSWORD -e "$mode" public.ecr.aws/supabase/postgres:17.12.0.002 \
      bash -c 'test -n "$PGPASSWORD" && test "$PGSSLMODE" = verify-full && pg_dump --version >/dev/null && printf "SELECT 42;\n"' -- ;;
  *) exit 2 ;;
esac
