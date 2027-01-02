# MoneyFlow — native exporter feasibility probe (Phase B1)

Phase B1 is not a production exporter. It does not connect to a
database or execute the dump recipes. It validates the existing reviewed recipes
and exercises the boundary with a fixed Python subprocess test double. No Docker,
WSL, VM, PostgreSQL service, real credentials, external network, or installation
is required. Python 3.11+ and the standard library suffice.

## Source and scope

The recipe fixture is copied unchanged from `scripts/database/test_fixtures/
supabase-3.4.0-dump.json` on MoneyFlow commit
`e8be25bf03e16dac8795af1ffff0125a79514ad2`. Its upstream source and MIT license
are retained in the fixture. `reviewed-options.json` is derived from the same
commit's `production_docker.py` DUMP_OPTIONS table, without executing that file.
Three script SHA-256 pins and the canonical option-manifest SHA-256 are checked
by the probe; line-ending changes outside the JSON values do not affect the pins.

The original repository on the Desktop is untouched. This separate workspace
contains no Git checkout, production connections, signing keys or backup data.

## Run

```powershell
cd native-exporter-prototype
python -B -m unittest -v
python -B probe.py
```

On January 2, 2027, the Windows sandbox ran ten tests successfully in 1.964
seconds. All three phases returned synthetic witnesses. The report explicitly
records `live_postgres: not-run` and `production_qualified: false`.

## What remains unverified

* Real Bash/sed/awk transformations, PostgreSQL client executable and dependency
  pins, and source-query/dump output parity with the existing Supabase CLI.
* A real synthetic PostgreSQL export and separate isolated restore, including
  Auth/RLS, database permissions, catalog and row parity.
* A production credential boundary: endpoint/TLS pinning, release after sealed
  runtime checks, process privileges, actual crash and swap controls, bounded
  output streaming, signer separation, publication and cleanup. The probe's
  five-second subprocess timeout and tiny acknowledgement size are **not** a
  production data-size or process-isolation guarantee.

## Phase B2 draft: native Linux PostgreSQL 16 smoke

`native_smoke.py` is the real native-execution rehearsal for an existing
GitHub-hosted Ubuntu 24.04 runner. GitHub's published image inventory lists
PostgreSQL 16, so the rehearsal uses the already installed version and records
tool versions and hashes; it installs nothing and does not claim PostgreSQL 17
equivalence or independently approved executable pins.

It starts two temporary PostgreSQL clusters sequentially, each accessible only
through an owner-only Unix socket. Clients use the reviewed recipe scripts via
native Bash, never Docker. A tiny seeded database exercises role export and
restoration, application table data, a synthetic identity and storage record,
reader grants and excluded tables. It launches the absolute PostgreSQL 16 executable in the foreground. Linux
pidfds, process identity, and Unix peer credentials bind startup and SIGINT
fast shutdown to the specific supervisor. The PID file and SQL checks confirm
the intended socket and data directory. The test process is a Linux subreaper
so surviving PostgreSQL descendants can be detected even if they change
sessions. It reaps the supervisor and verifies descendant, socket, and
lock-file absence before removing the synthetic work directory. A timeout or
unconfirmed shutdown fails the job and preserves the workspace. Forced runner
termination leaves cleanup unverified. The portable tests use mocks and do not
start PostgreSQL.
The native smoke uses no production data or credentials, does not exercise real
Supabase Auth/PostgREST, does not create an encrypted backup, and does not test
production crash or cancellation cleanup.

Local validation: 18 portable guard/test-double tests passed in 1.927 seconds
on January 2, 2027; Python syntax, draft workflow YAML and branch opt-out checks
also passed. Live Linux smoke execution remains unverified.

Proposed publication (separate approval): create
`feature/disposable-native-exporter-smoke` from verified main, add this reviewed
prototype directory, install `hosted-workflow.draft.yml` at the already existing
registered `.github/workflows/synthetic-database-recovery.yml` path *on that
branch only*, and install the draft Vercel opt-out as root `vercel.json` after
reviewing any existing config. Do not change main or the production workflow,
create a PR, supply any environment secrets, or enable deployments. Confirm
standard public-repo runner visibility, actual registration and billing settings
before dispatch. Independently review the published SHA and obtain a separate
explicit dispatch approval. The job has eight-minute timeout, no production
environment, only read-only checkout permissions, no OIDC, artifacts, or cache.

If the native toolchain or synthetic parity fails, record the failing phase and
stop. A PostgreSQL 17 native qualification and complete security acceptance
remain separate gates, even after a successful smoke test.
