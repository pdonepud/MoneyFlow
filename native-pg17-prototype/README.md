# MoneyFlow native PostgreSQL 17.12 preparation

This local prototype extends the accepted native PostgreSQL 16 smoke from
commit c34412331ee5742f22e4a2564104621c99fb4015 and run 53278125658, attempt 1.
The Phase B2 branch and evidence remain the accepted PostgreSQL 16 record.

## Package evidence

The official PGDG noble-pgdg AMD64 InRelease was signed on December 26, 2026
at 17:32:14 UTC. Its signature was verified with PostgreSQL Debian Repository
fingerprint B97B0AFCAA1A47F044F244A07FCC7D46ACCC4CF8. The signed SHA-256
and size matched the complete main/binary-amd64/Packages.gz. The exact
three downloaded .deb archives matched the authenticated records in
pgdg-lock.json. The lock also records direct ELF dependencies, interpreter
paths and binary SHA-256 values extracted from the authenticated bytes.

- postgresql-17 and postgresql-client-17 use 17.12-1.pgdg24.04+1.
- libpq5 uses 18.7-1.pgdg24.04+2. This is the separately pinned supporting
  shared library and satisfies the version requirement of the 17.12
  client package. PostgreSQL 17.12 supplies the tools and server.

The archive manifest lists dependencies for a conventional installed package.
This rehearsal uses the versioned binaries and bootstrap share files directly,
so it does not install postgresql-common, start a service, or run package
maintainer scripts. PostgreSQL JIT is disabled and verified. The authenticated
postgres executable has no direct libLLVM dependency. The workflow verifies
dynamic dependencies for the tools it actually invokes, including resolution
of the extracted libpq. Other native libraries, the loader, locale files and
system time zone data come from the trusted standard Noble runner. Those host
components are outside the PostgreSQL file pins and still need live checks.

## Proposed hosted execution

1. Recheck the upstream security release and live signed metadata. Stop if
   the pin is superseded by a security release or its exact package records
   are unavailable. There is no automatic version substitution or upgrade.
2. After separate approval, publish a new branch named
   feature/disposable-native-pg17-smoke from the latest independently verified
   main. Place the prototype in native-pg17-prototype and install the draft
   at the existing registered .github/workflows/synthetic-database-recovery.yml
   path on that branch. Include the reviewed root vercel.json opt-out in the
   first published commit after checking the deployment baseline.
3. After a separate dispatch approval, dispatch that existing workflow on
   the disposable ref with reviewed_sha equal to the published commit.
   The job checks the full branch ref, event, runner class and SHA before
   the pinned read-only checkout. There are no secret or environment inputs.
4. The standard Ubuntu 24.04 x64 job checks GnuPG's signer, a 14-day signed
   metadata freshness window and any supplied expiry. It downloads the
   reviewed packages, verifies complete bytes and uses dpkg-deb --extract
   without elevation. It verifies the exact executables, bootstrap share
   paths and loader resolution before starting synthetic work.
5. The receipt records the source and target identities, private Unix socket
   checks, IPv4 and IPv6 kernel TCP listener snapshots, native role/schema/data
   exports, PostgreSQL 17 transaction_timeout handling, restoration, row and
   grant parity, exclusions, verified shutdown and workspace removal. The
   kernel snapshots correlate socket inodes to the tracked postmaster.
6. A normal pass requires both workspace removal receipts and a successful
   GitHub conclusion, with no unexpected runs, deployments, artifacts, caches
   or secret patterns. A failed dependency check starts no cluster. On an
   inconclusive native run the tool workspace is retained for the remainder
   of the ephemeral job, and forced job termination leaves cleanup unverified.

Estimated hosted runtime is 1-3 minutes, with a 10-minute job timeout.
Preparation is capped at 180 seconds and native execution at 300 seconds,
with a bounded final signal grace. Standard hosted Actions compute is free
for this public repository. No paid service is involved.

## Local validation and scope

Run the portable tests with python -B -m unittest. They use Python test
doubles and local files only. The live checks still need to confirm runner
library availability, executable relocation, actual kernel listener and
process observations, and the synthetic export/restore result.

The Supabase PostgreSQL 17.12.0.002 image is a separate build with its own
packaging and extension set. Synthetic success does not qualify Supabase extensions,
Auth or RLS, cross-version recovery, H1, M1, production security or activation.

Sources

- https://www.postgresql.org/download/linux/ubuntu/
- https://www.postgresql.org/support/security/17/
- https://www.postgresql.org/docs/17/release-17-12.html
- https://docs.github.com/en/actions/concepts/billing-and-usage
