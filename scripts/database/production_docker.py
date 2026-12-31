"""The Supabase CLI may only inspect or run the reviewed PostgreSQL dump image."""
import hashlib

IMAGE = "public.ecr.aws/supabase/postgres"
TAG = IMAGE + ":17.12.0.002"
DIGEST = IMAGE + "@sha256:0b64586fb84124b9070525a6528616594a1aa84a75d84cd4c3d43acc8de3ba92"
DUMP_ENV = set("""PGHOST PGPORT PGUSER PGPASSWORD PGDATABASE PGCONNECT_TIMEOUT PGSSLMODE
PGSSLROOTCERT PGSSLROOTCERT_PEM EXTRA_FLAGS EXTRA_SED INCLUDED_SCHEMAS EXCLUDED_SCHEMAS
RESERVED_ROLES ALLOWED_CONFIGS""".split())

# CLI v3.4.0, ac6b3b6b68d76e1a70d5f9b0073fea7524b80374:
# pg-dump.scripts.ts, pg-dump.env.ts and the inline-CA prelude in pg-dump.run.ts.
# Values interpreted by sed or expanded into pg_dump flags must match our
# three fixed export commands as well as the script bytes.
INLINE_CA = """printf '%s' "$PGSSLROOTCERT_PEM" > /tmp/supabase-root.crt || exit 1\n"""
DUMP_OPTIONS = {
    "37a5b66b5edc390c44804e1eb4a0bc8e26cf2fdaad81becb81059c3a94a04e81": {
        "RESERVED_ROLES": "anon|authenticated|authenticator|cli_login_.*|dashboard_user|pgbouncer|postgres|"
                          "service_role|supabase_.*|pgsodium_keyholder|pgsodium_keyiduser|pgsodium_keymaker|pgtle_admin",
        "ALLOWED_CONFIGS": "pgaudit.*|pgrst.*|session_replication_role|statement_timeout|track_io_timing",
        "EXTRA_SED": "/^--/d",
    },
    "5cd57189f6565ddf651ff149995398a4c9b1971ca34a0093a77c011a41f21d64": {
        "EXCLUDED_SCHEMAS": "information_schema|pg_*|_analytics|_realtime|_supavisor|auth|etl|extensions|"
                            "pgbouncer|realtime|storage|supabase_functions|supabase_migrations|cron|dbdev|graphql|"
                            "graphql_public|net|pgmq|pgsodium|pgsodium_masks|pgtle|repack|tiger|tiger_data|"
                            "timescaledb_*|_timescaledb_*|topology|vault",
        "EXTRA_SED": "/^--/d",
    },
    "c943c7a926122ea0649ddd4bf9b8fb9b12bed23ac9f33da0b489ac83e687d241": {
        "INCLUDED_SCHEMAS": "*",
        "EXCLUDED_SCHEMAS": "information_schema|pg_*|graphql|graphql_public|pgsodium|pgsodium_masks|pgtle|repack|"
                            "tiger|tiger_data|timescaledb_*|_timescaledb_*|topology|vault|etl|extensions|pgbouncer|"
                            "realtime|supabase_migrations|_analytics|_realtime|_supavisor",
        "EXTRA_FLAGS": '--exclude-table "storage"."buckets_vectors" --exclude-table "storage"."vector_indexes"',
    },
}
OPTION_NAMES = set().union(*DUMP_OPTIONS.values())


def invocation(args, label, environ):
    env = {"PATH": "/usr/bin:/bin", "HOME": environ["HOME"]}
    if args == ["image", "inspect", TAG]:
        return ["image", "inspect", DIGEST], env
    if args[:2] != ["run", "--rm"]:
        raise ValueError
    flags = ["run", "--rm", "-i", "--pull=never", "--log-driver=none", "--read-only",
             "--cap-drop=ALL", "--security-opt=no-new-privileges", "--pids-limit=64",
             "--ulimit", "core=0:0", "--cpus=1", "--memory=512m", "--memory-swap=512m",
             "--tmpfs", "/tmp:rw,nosuid,nodev,size=64m", "--label", "moneyflow.backup=" + label]
    i = 2
    seen = set()
    while i < len(args) and args[i] != TAG:
        flag, value = args[i:i+2]
        field = (flag, value if flag == "-e" else "")
        if field in seen:
            raise ValueError
        seen.add(field)
        if (flag, value) == ("-e", "PGPASSWORD"):
            i += 2
            continue
        if flag == "-e" and value in DUMP_ENV:
            env[value] = environ[value]
        elif flag == "--network" and value == "host":
            pass
        elif flag == "--add-host" and value == "host.docker.internal:host-gateway":
            pass
        else:
            raise ValueError
        flags.extend([flag, value])
        i += 2
    if (args[i:i+3] != [TAG, "bash", "-c"] or len(args[i:]) != 5 or args[-1] != "--"
            or ("-e", "PGPASSWORD") not in seen):
        raise ValueError
    for key in ("PGHOST", "PGPORT", "PGUSER", "PGDATABASE"):
        if not env.get(key) or not env[key].isprintable():
            raise ValueError
    if ("--network", "") not in seen:
        raise ValueError("Incomplete dump request")
    if not (env["PGPORT"].isascii() and env["PGPORT"].isdecimal() and 1 <= int(env["PGPORT"]) <= 65535):
        raise ValueError
    script = args[-2]
    if script.startswith(INLINE_CA) != ("PGSSLROOTCERT_PEM" in env):
        raise ValueError
    roots = {"system", "/etc/ssl/certs/ca-certificates.crt"}
    if "PGSSLROOTCERT_PEM" in env:
        roots = {"/tmp/supabase-root.crt"}
    root_cert = "/tmp/supabase-root.crt" if "PGSSLROOTCERT_PEM" in env else "system"
    if env.get("PGSSLROOTCERT", root_cert) not in roots:
        raise ValueError
    options = DUMP_OPTIONS.get(hashlib.sha256(script.removeprefix(INLINE_CA).encode()).hexdigest())
    if options != {k: env[k] for k in env.keys() & OPTION_NAMES}:
        raise ValueError
    if env.get("PGSSLMODE") != "verify-full":
        if "PGSSLMODE" not in env:
            flags.extend(["-e", "PGSSLMODE"])
        env["PGSSLMODE"] = "verify-full"
    if "PGSSLROOTCERT" not in env:
        env["PGSSLROOTCERT"] = root_cert
        flags.extend(["-e", "PGSSLROOTCERT"])
    # Docker persists -e values in container metadata. Feed the password to the
    # trusted dump shell through stdin; only the fixed prelude appears in argv.
    script = ('IFS= read -r pattern < /proc/sys/kernel/core_pattern || exit 1\n'
              '[[ "$pattern" == core && "$(ulimit -Sc)" == 0 && "$(ulimit -Hc)" == 0 ]] || exit 1\n'
              'IFS= read -r PGPASSWORD || exit 1\nexport PGPASSWORD\n' + args[-2])
    return [*flags, DIGEST, "bash", "-c", script, "--"], env
