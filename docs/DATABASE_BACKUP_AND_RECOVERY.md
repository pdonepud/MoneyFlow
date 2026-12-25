# MoneyFlow database backup and recovery

For the manual GitHub-hosted producer, see [Production backup workflow](PRODUCTION_BACKUP_WORKFLOW.md).

Use this procedure to create an encrypted logical backup and rehearse recovery in a fresh local Supabase database. A successful backup produces ciphertext and a detached signed manifest, and prints the ciphertext SHA-256. Recovery reports success only after verifying the committed completion receipt, SQL security checks and source fingerprint. Authentication and cross-account API acceptance tests follow that commit.

## Toolchain

The scripts use Python 3.11+ and its standard library. Implementation tests used Python 3.15.2, Docker Engine 29.6.1, Supabase CLI 3.4.0 and age 1.3.2. Supply the actual native executables on PATH or set `MONEYFLOW_SUPABASE_BIN` and `MONEYFLOW_AGE_BIN` to their absolute paths. The Supabase executable installed by the pinned npm runner works without adding an application dependency. Recovery uses the target container's PostgreSQL 17 client over its Unix socket.

| Image | Version | Immutable registry digest (SHA-256) |
| --- | --- | --- |
| public.ecr.aws/supabase/postgres | 17.12.0.002 | `0b64586fb84124b9070525a6528616594a1aa84a75d84cd4c3d43acc8de3ba92` |
| public.ecr.aws/supabase/gotrue | v2.198.0 | `ba8c0c82c574756c835c696df2a2c698020cc408a42034013d3712e34de7964d` |
| public.ecr.aws/supabase/postgrest | v16.6 | `5ce030c153500fe90ba157da4da8ba99ab51d3bc7b95e071bd0b544b67a632f7` |
| public.ecr.aws/supabase/kong | 2.8.1 | `1b53405d8680a09d6f44494b7990bf7da2ea43f84a258c59717d4539abf09f6d` |
| docker.io/library/postgres | 17.12-bookworm (SQL regression fixture) | `1eff563f6c868b9b433566e9f3cf6e5c79fbd3b95bf70ec7277d376cdbfc50d7` |

The four Supabase images are the service set from the Auth/RLS drill. The SQL regression fixture uses the cached standalone image with networking disabled. Review digests, CLI flags, catalog changes and restored permissions together before upgrading.

## Sign and encrypt a backup

Use the pinned Supabase and age executables plus OpenSSH with SSHSIG support (tested with Windows OpenSSH 9.5p2). Signing uses Ed25519 via `ssh-keygen -Y sign` and verification uses `ssh-keygen -Y verify` in the `moneyflow.database-backup.v1` namespace. No application dependency or custom cryptography is required.

The operator supplies a dedicated Ed25519 signing identity, an independent producer **public** key pin, an approved X25519 age recipient and an expected project identity. Keep the trust policy under operator-controlled permissions outside backup storage. Provision the same trusted policy independently on the restore machine. Provision it outside every R2 download or sync directory. The R2 downloader and its credentials must have no write access to the policy or its parent directory. A policy downloaded with the archive cannot establish independent trust. Use this shape, with the key type and base64 public key only (omit any SSH key comment).

```json
{
  "source": "local:my-fixture",
  "recipient": "<approved-public-age-recipient>",
  "producer_key": "ssh-ed25519 <approved-producer-public-key>"
}
```

Use `local:<configured-project-id>` for an explicitly selected local source and `supabase:<project-ref>` for a separately authorized hosted export. The trusted operator controls the CLI workdir, Docker engine, credentials and source database. Restrict the signing key to the producer. The exporter does not need the age private identity. Distribute new public pins through the trusted channel when rotating keys and retain dated policies for older backups.

Create private directories for the workdir, encrypted output and system scratch on encrypted local storage outside Git and synchronized folders. Restrict Windows ACLs or use private Unix directories and `umask 077`. Use a filesystem supporting hard links. Use distinct paths for every backup. Replace placeholders in the PowerShell examples before execution.

```powershell
$env:MONEYFLOW_AGE_RECIPIENT = '<approved-public-age-recipient>'
python -B scripts/database/backup.py --local-project my-fixture --workdir C:\Recovery\source --output C:\Recovery\objects\fixture.age --policy C:\Recovery\trust\fixture.json --signing-key C:\Recovery\keys\producer.mf-signing-key
```

Local export checks the selected database container, project label, and loopback port against the configuration before and after export. On Windows and on Linux clients connected to Docker Desktop, the CLI dump helper uses the bridge to reach the source's loopback publication. The exporter checks source permissions and compares catalog fingerprints across the three exports. The authenticated ciphertext contains the roles, schema and data SQL, their byte lengths and SHA-256 digests, and catalog fingerprint. Data is exported with COPY and excludes `storage.buckets_vectors` and `storage.vector_indexes`. The separate signed `.age.manifest.json` binds the exact ciphertext SHA-256, source, recipient, format and UTC creation timestamp. Version 2 additionally signs the UTC start and end of the three exports and the consistency classification `separate-role-schema-data-snapshots`. Signed version 1 remains readable using its original catalog fingerprint and the current independent security contract. Retain both files and the inventory checksum. A crash during publication can leave an unpaired manifest; select only complete pairs. Unsigned legacy backups require a separately reviewed recovery procedure.

The timestamp is a producer assertion, not a freshness service. An older valid backup from the approved producer can still verify. Choose the intended recovery point from a trusted inventory. The three CLI exports, the checks and the row counts do not share a snapshot. Quiesce writes, signups, migrations and role changes for a coordinated recovery point; count-preserving updates can go undetected.

## Provision and approve a disposable target

Use the dedicated provisioner on a trusted local Docker daemon with the pinned PostgreSQL and Auth images cached. The initial drill exposed wildcard port publication. The recovery target has no published ports and uses Docker network mode `none`. During bootstrap a transient pinned Auth migrator shares its loopback namespace. It exits before PostgreSQL restarts with TCP disabled. All restore connections use a private Unix socket.

```powershell
python -B scripts/database/recovery_target.py --receipt C:\Recovery\trust\drill.target.json
```

The provisioner creates a randomly named and labeled new volume and container, starts PostgreSQL as its non-root user with all capabilities dropped and no-new-privileges, initializes the managed Auth schema and establishes the strict defaults for future application objects. Protect the new receipt in private operator storage. Inspect the reported project and **full immutable container ID** independently before approving them. The receipt pins the volume nonce, project, container and live PostgreSQL system identifier. It also pins a digest of the newly initialized cluster's logical dump, including data across dumpable databases. Provisioning checks that digest twice. Recovery compares it before decryption and again before claiming the cluster. Create a fresh receipt for Stage B. This covers logical contents visible to pg_dumpall, excludes role passwords, and assumes exclusive trusted Docker administration. The guard rechecks the image digest, required sole mount, exclusive volume attachment, host configuration, live data directory, socket and network isolation. Docker administrators, the local engine endpoint and host OS are trusted.

```powershell
python -B scripts/database/recover.py --project <reviewed-project> --approve-disposable <reviewed-full-id> --receipt C:\Recovery\trust\drill.target.json --backup C:\Recovery\objects\fixture.age --sha256 <inventory-sha256> --policy C:\Recovery\trust\fixture.json --identity C:\Recovery\keys\age-identity.txt
```

Recovery hashes a private copy, verifies the signed manifest against the pinned identity/source/recipient, checks confinement, decrypts, and validates the inner archive. A second target check precedes a one-use database claim. Concurrent or subsequent claims fail. Discard the claimed target after any failure, even if SQL rolled back. A failure during provisioning may leave an empty receipt file; choose a new path for the next attempt.

## Executable SQL and permission acceptance

Only restore from trusted database administrators and a trusted producer. A signature authenticates who approved the bytes; executable SQL can still have harmful effects inside the disposable cluster. Recovery runs restricted psql with startup files disabled, errors fatal, a random session restriction key, an explicit transaction and a savepoint. Compatible outer pg_dump restriction markers are replaced while preserving the dump contents. After roles, schema and COPY data load, trigger behavior returns to normal. Permission reconciliation, the independent security contract and source parity must pass, and the original savepoint must still exist. Success requires a nonce written at the end to be visible from a fresh connection after commit. Early EOF or client exit cannot produce that receipt. A dump that commits early can leave partial state in the disposable target; quarantine and discard it. These checks cannot make adversarial signed SQL safe.

The contract runs on the **source before export** and again on the **restored target before commit**. Among the two API roles, only authenticated may perform finance CRUD and execute the reviewed quota RPC. Neither may directly access advisor usage, acquire additional role authority, create in public, obtain grant options, or receive extra whole-table or column rights. Global and public-schema table/function defaults for the current application object owners must grant no API or PUBLIC access to future objects. The contract and migration preflight also reject membership administration granted to either API role, including ADMIN-only membership with both INHERIT and SET disabled. Inspect the API roles as recipients of administrative authority. Platform administrators that manage membership in the API roles are a separate direction of grant. Explicit grants then apply per object. The quota function must match the reviewed migration body (LF-normalized), signature, definer and search-path requirements. The contract checks migration-defined primary keys, four secondary index definitions, and the columns, referenced table, validation status and delete behavior of the composite goal-ownership foreign key. The independent check requires the internal INSERT/UPDATE check triggers and UPDATE/DELETE action triggers for the reviewed ownership FKs to fire on normal writes. It verifies the validated advisor window-kind and nonnegative request-count checks against the original definitions and requires both columns to remain non-null. Matching source and target fingerprints alone cannot satisfy these checks. Newly API-accessible public views or routines fail verification. Catalog parity also covers indexes, views, owners, ACLs, constraints, policies, functions, triggers and role memberships. Replica-mode import bypasses FK triggers; the script explicitly checks application account and savings-goal relationships. Row counts are a completeness signal.

**Proposed forward migration.** Review `supabase/migrations/202611250001_harden_finance_privileges.sql` before any hosted rollout. The original migrations stay intact. The proposal limits existing table and column grants, the advisor RPC, public-schema CREATE, and future table/function grants for the reviewed postgres owner. It aborts for unexpected API role memberships or application owners. Inventory `pg_default_acl` globally and per schema, existing schema/table/column/routine ACLs, grant options and dependent grants, memberships, application/migration owners and future deployment identities. Check all exposed API schemas, extensions, service roles, and clients relying on implicit permissions. Global postgres default changes affect future objects in other schemas. Plan explicit grants for those clients and test with the real owner model in staging before approval. Additional owners require separate review. The exporter never repairs its source. [PostgreSQL default privileges and schema scope](https://www.postgresql.org/docs/17/sql-alterdefaultprivileges.html)

For service-level acceptance, perform separate controlled synthetic Auth/PostgREST verification after the confined restore stage. Fresh password sign-ins for both restored accounts, restored IDs, owner CRUD, cross-account read/write denials and advisor restrictions on the restored database remain a separate acceptance gate. The automated signed drill tests Auth/RLS on the source and checks restored rows through SQL. Run the service acceptance on an isolated restored fixture after the SQL phase before declaring service recovery complete. Keep application clients off the recovery target during SQL execution. To dispose of the fixture, remove **only** the reviewed container ID, then its exact project-named volume. Never prune the daemon.

When handling real data, verify encryption at rest on the storage backing the Docker recovery volume, including the Docker Desktop or WSL virtual disk where applicable. PostgreSQL stores restored rows there independently of host scratch. Use a private, encrypted scratch filesystem for the OS temporary directory, output staging and keys (for example BitLocker or LUKS). The scripts require owner-only POSIX private key files and enclosing key directories. Windows checks the owner and DACL for access by the operator, SYSTEM or local administrators and sets a private inheritable DACL on fresh scratch directories before writing. Use trusted ancestor directories and do not share the operator account or Docker socket. Private keys must be ordinary, singly linked files. Junctions and symlinks in operator paths are rejected. Encryption at rest, swap, snapshots, backup software and the host's security remain operator responsibilities.

Normal exits and handled failures unlink temporary files. On interruption, stop the specific job and its helpers, identify its exact scratch path, receipt, container and volume, discard the claimed target, and remove only that job's leftovers. Never use wildcard cleanup on shared storage. Unlinking does not establish secure physical erasure.

All size settings are positive decimal bytes. Defaults for `MONEYFLOW_MAX_CIPHERTEXT_BYTES`, `MONEYFLOW_MAX_MEMBER_BYTES`, `MONEYFLOW_MAX_AGGREGATE_BYTES`, and `MONEYFLOW_MAX_SCRATCH_BYTES` are 512, 384, 512 and 2048 MiB respectively. Recovery conservatively reserves four ciphertext lengths plus 1 MiB for its copy, decrypted ZIP, extracted SQL, restore script and metadata. Before publication the producer checks the actual encrypted file against this same configured recovery budget. The largest acceptable ciphertext is the smaller of the ciphertext limit and the integer floor of (scratch limit minus 1 MiB) divided by four. The restore host must provide that budget and sufficient actual free space. Use a dedicated filesystem or quota to bound concurrent jobs and Docker volume growth. The exporter's scratch budget includes files retained in the CLI's private temporary directory between commands. That directory is removed before sealing. Live writes inside a helper process, PostgreSQL storage and concurrent jobs need a filesystem quota for a hard cap. Only the four expected stored ZIP members are admitted. Version 2 exports use classic ZIP within the writer's size threshold.

Subprocesses receive an explicit environment allowlist. Only a hosted Supabase command gets explicitly selected Supabase credentials. Synthetic/local commands use the pinned local Docker endpoint. Age verifies the checksum of the independently pinned public recipient before the first export. Use clean OS profiles and trusted tool paths because Docker, OpenSSH and the Supabase CLI can read their own local configuration. Command failures suppress child diagnostics. For troubleshooting, reproduce with synthetic records.

Run `python -B scripts/database/check_staged.py` before a commit, or invoke it from an existing pre-commit hook. It examines staged blobs for recognizable ciphertext, private keys and dump formats even after renaming. For a clean PR checkout, use full commit IDs from the trusted CI event and fetch full history for both endpoints:

```sh
python3 -B scripts/database/check_staged.py --base "$PR_BASE_SHA" --head "$PR_HEAD_SHA"
```

Range mode scans added or changed destination blobs from the unique merge base through the head tree. Renames are checked at their destination even if the blob bytes are identical. The command exits unsuccessfully for a missing endpoint or object, non-commit, shallow repository, or missing or ambiguous merge base. It covers the final PR tree; material added and removed entirely within intermediate commits is outside this check. No remote workflow is enabled by these commands.

Filename exclusions and signature detection cannot identify arbitrary encodings, alternate formats or all snippets. Keep backups and keys outside the checkout.

## Key custody and recovery limits

Keep the private identity in a recovery secret store, with a separately protected offline recovery copy. Test access and decryption periodically. Retain prior identities until every archive encrypted for them has expired or been re-encrypted and verified. Revoke export credentials independently of encryption key rotation. Never store a private identity beside the backup or distribute it to the export runner.

The preceding local drill demonstrated synthetic password authentication and user isolation with compatible Supabase services. Hosted restore is unverified and the recovery entry point rejects hosted targets. Managed role differences, grantors, extensions, SQL deparser/search-path differences and changed default ACLs can cause a safe parity failure. A reviewed hosted procedure must address these differences explicitly. Do not delete assertions to make a restore pass.

Database dumps omit Storage object bytes, hosted settings, Auth JWT/signing and API keys, OAuth/SMTP secrets, deployed Edge Functions and external services. Manage customizations to managed schemas, Realtime publications, migration history, custom role passwords and any Vault/pgsodium root key separately. Inventory the project's actual dependencies before declaring disaster recovery complete. This phase provisions no scheduler, cloud destination, retention job or alert. [Supabase backup and restore guide](https://supabase.com/docs/guides/platform/migrating-within-supabase/backup-restore)

## Regression commands

```powershell
python -B -m unittest discover -s scripts/database -v
# Include the real age round trip and disposable PostgreSQL transaction test
$env:MONEYFLOW_TEST_AGE_BIN = '<absolute-path-to-age.exe>'
$env:MONEYFLOW_TEST_POSTGRES = '1'
python -B -m unittest discover -s scripts/database -v
```

For the synthetic Supabase migration and signed backup/restore acceptance test, also set `MONEYFLOW_TEST_SUPABASE=1`, `MONEYFLOW_TEST_SIGNED_DRILL=1`, and `MONEYFLOW_SUPABASE_BIN` to the absolute pinned CLI executable. The fixture publishes ephemeral loopback ports for simulated clients. The restore target stays disconnected. All fixture images must already be cached.

### Linux reproduction

Use a disposable Linux host with Python 3.11+, OpenSSH SSHSIG, the pinned Linux amd64 tool binaries and cached image digests listed above. Use a trusted local Docker Engine socket at `/var/run/docker.sock`, encrypted private temporary storage and a synthetic-only account. Validate tool versions and image digests before the run. The named service containers use `--pull=never`. Ensure the CLI dump helper image for the pinned version is also cached. From the repository root:

```sh
umask 077
export TMPDIR=/absolute/path/to/private-encrypted-scratch
export MONEYFLOW_TEST_AGE_BIN=/absolute/path/to/age
export MONEYFLOW_SUPABASE_BIN=/absolute/path/to/supabase
export MONEYFLOW_TEST_POSTGRES=1 MONEYFLOW_TEST_SUPABASE=1 MONEYFLOW_TEST_SIGNED_DRILL=1
python3 -B -m unittest discover -s scripts/database -v
```

The portable tests include Linux modes, FIFOs and symlinks on POSIX and a junction test on Windows. The PostgreSQL fixture exercises independent catalog checks, count-preserving drift, rollback, permissions and one-use recovery. The service fixture exercises signup, password sign-in, owner CRUD, cross-account denials and advisor permissions against the forward migration. Local verification does not establish hosted or remote CI compatibility.

The earlier local regression run covered 43 database tests. Windows passed 42 and skipped the POSIX-only test, including a successful signed synthetic Supabase export and isolated restore. Ubuntu 24.04 under WSL passed 37 and skipped six platform or tool-dependent tests. The subsequent WSL service acceptance is recorded below. Native hosted Linux, hosted recovery and the production DDL-owner inventory remain outstanding.

## Cloudflare R2 transport

Use the optional Python transport with the existing signed backup pair. The private Standard bucket is `moneyflow-backups`. Store the account ID, prefix, run ID, expected ciphertext SHA-256 and backup time in a trusted inventory. Keep the approved source, recipient and producer public key in the separately provisioned local policy. Choose the inventory entry independently for each recovery.

Each upload assigns a UUID. The writer puts `<prefix>/<uuid>/backup.age`. A separate read-only client downloads the entire object to private scratch. Its SHA-256 must match the inventory and the verified producer signature before the writer puts `backup.age.manifest.json` alongside it. Both PUTs require an unused key. Download requires both objects and validates them before publishing the local pair. Use the private directory, disk budget and hard-link requirements above. A failed upload can leave a partial run. An interrupted final PUT can leave an ambiguous result; use the read-only download command with that exact ID and trusted hash to resolve it.

Use `synthetic/` for drills and clean up both keys explicitly. The configured lock protects each object under `completed/` for 30 days from its creation, including orphan ciphertext. The configured lifecycle expires objects under that prefix after 30 days. Allow for asynchronous deletion. The monthly budget alert is $1. The transport needs only bucket-scoped object access and has no administrative operations. For a separately authorized retained backup, use the upload and download commands in the operator procedure with the explicit prefix `completed`.

Use a standalone local terminal with recording, debugging and transcription disabled. Supply the bucket-scoped S3 access key ID and secret at the hidden prompts for the indicated role. Use a clean trusted Python environment and OS profile. Keep credentials out of shell variables, environment variables, AWS profiles, arguments, scripts and the repository. The SDK receives the pair in process memory. The signature verifier uses its existing child environment allowlist. The current temporary writer and reader credentials expire December 6, 2026.

[Operator procedure for the synthetic round trip](R2_SYNTHETIC_DRILL.md)

### Live synthetic drill acceptance

**Operator-reported result.** The operator created the signed encrypted backup, uploaded it under `synthetic/`, verified the upload, independently downloaded it using the read-only credential, and verified its signature and SHA-256. The isolated restore committed and passed catalog parity and MoneyFlow permission checks. The operator removed the synthetic R2 objects.

**Independent local checks.** The source project `moneyflow-source-a60407e48388` and recovery project `moneyflow-recovery-420dafadd973` matched their receipts. The recovery cluster had its original private socket, disabled TCP, network mode `none`, exclusive nonce-labeled volume and one committed completion row. The source and restored user IDs matched for both fixture accounts. The first account owned the sole paycheck (123 cents on 2026-01-01) and both advisor usage rows (one minute and one day counter, each at 1). All seven application tables matched on row count and a digest over the complete rows. The other five finance tables were empty. No application row had a missing user. The independent permission contract passed on both databases.

**Original R2 fixture limitation.** The fixture generated each original password with `secrets.token_hex(20)` and kept it in process memory through the source sign-in. Fixture preparation ended without retaining the passwords. Original-password sign-ins could not be tested for this fixture. The separate WSL fixture below retained its passwords through acceptance.

**Isolated service-test procedure.** Use a disposable copy of the recovered database on a fresh volume, with PostgreSQL, pinned GoTrue, pinned PostgREST and a test client sharing a separate network namespace with network mode `none`. Bind test services to that namespace's loopback, publish no ports and give the services no access to the original recovery volume. Sign in both accounts with their original fixture passwords and check each returned UUID. Exercise owner CRUD on every finance table from both accounts, verify cross-user SELECT/UPDATE/DELETE affect zero rows and cross-user INSERT and owner reassignment fail, then reread as owner to confirm the rows survived unchanged. Exercise singleton tables before the other owner's row exists to distinguish RLS denials from unique-key conflicts. Check the cross-owner priority-goal foreign key, advisor RPC and usage counters, direct usage-table denials, and anonymous denials for each table and the RPC. A future fixture for this gate needs operator-held synthetic passwords retained through acceptance.

**Combined Linux and application acceptance, November 30.** The operator approved a fresh synthetic fixture and a separate service-validation copy, then enabled Docker Desktop integration for Ubuntu 24.04 under WSL 2. The Linux client reached Docker Engine 29.6.1 over the required Unix socket. Linux amd64 Supabase CLI 3.4.0 and age 1.3.2 matched their release digests. The drill applied the repository migrations to fresh source `moneyflow-source-3fb304f4d3d2`, successfully signed in both synthetic users and retained their original credentials in an operator-only file (0600). Each of the six finance tables had one row per user. Four advisor usage rows covered both users. The source permission contract passed.

**Role export diagnosis.** The original Linux invocation was `supabase db dump --workdir <private-source-workdir> --role-only`. It reached the helper, received a loopback connection refusal and produced zero SQL bytes. The failed producer run left output and scratch empty. The same invocation with `--network-id bridge` succeeded and returned 297 bytes with the same pinned CLI, checked source, workdir, Docker socket and filtered environment. Raw diagnostics and SQL from the comparison were confined to private temporary storage and removed. The exporter now selects the bridge for local Docker Desktop dumps on Linux as well as Windows. Hosted exports and conventional Linux Docker Engine retain their previous network selection.

**Independent end-to-end result.** The signed age backup and verified isolated restoration passed under Ubuntu 24.04 WSL 2 with Docker Desktop 29.6.1. The recovery target denied a physical replication connection under its existing access rules. For service testing the operator-approved disposable target was cleanly stopped, copied to a fresh volume, restarted and checked for its original cluster identity and disabled TCP. The separate copy served pinned Auth and PostgREST over private loopback with no published ports. Both users signed in with their original passwords and retained their original UUIDs. Complete recovered rows matched the source for both users across all six finance tables. Owner CRUD, cross-account CRUD restrictions, rejection of ownership reassignment and the cross-owner priority-goal constraint passed. The advisor RPC incremented the expected counters for each user. Direct advisor table access and anonymous finance and RPC access were denied. Anonymous UPDATE and DELETE checks used row filters so the unfiltered-mutation guard did not mask authorization.

**Cleanup and limits.** Private WSL scratch was empty after recovery. The drill removed 11 verified synthetic containers, four named volumes and both private drill directories, including synthetic credentials, keys, backups, the Windows venv and WSL drill tools. The unrelated container, volume and network inventories matched before and after cleanup. The live R2 result remains operator-reported from the earlier Windows drill. Native Linux and GitHub-hosted runner integration, hosted recovery and production readiness have not been established.

## Proposed GitHub-hosted Ubuntu acceptance

The manual `Synthetic database recovery` workflow runs one standard x64 Ubuntu 24.04 job with a 30-minute timeout. It checks the local Unix socket, Linux server OS, absence of WSL and Docker Desktop, Docker client/server 28.0.4, distribution Python 3.12.3 and OpenSSH 9.6p1. GitHub updates its runner image. A changed version requires reviewing the new image and updating the pin. A conventional Linux Docker Engine uses the Supabase CLI's default helper networking. Only local Windows or Docker Desktop exports select the bridge explicitly. A hosted run is needed to validate the default path end to end.

The only external action is checkout v4.2.2 pinned to its full commit, with credential persistence disabled and read-only contents permission. The installer verifies the Linux Supabase CLI 3.4.0 npm tarball with SHA-512 and the age 1.3.2 release with SHA-256 before extracting executables. The job pulls PostgreSQL, GoTrue and PostgREST by digest. It tags the verified PostgreSQL image locally for the CLI dump helper. There is no R2 stage, deployment environment, artifact upload or Actions cache.

The job runs the helper-network regression and failed-export cleanup test, then provisions the disposable two-user source and applies the repository migrations. It seeds both users' rows across all six finance tables, exercises the quota RPC, exports roles/schema/data, signs and encrypts the backup and restores it with the existing trust and isolation checks. With a separate cold copy it verifies original-password sign-ins, UUIDs, complete rows, the CRUD and ownership matrix, advisor counters and anonymous denials. Fixture passwords and JWTs stay in process memory except where supplied to the disposable Auth and REST services. Key files and backup staging live in private job storage. The test subprocess gets an explicit environment and its diagnostics are suppressed. Per-fixture cleanup runs through unittest cleanups and finally blocks. The job checks Docker container, volume and network inventories and empty scratch, then removes its job directory even on failure. The hosted VM is discarded after termination.

**First dispatch.** Obtain approval to commit and push the reviewed feature branch. GitHub must also have a dispatch-enabled workflow at `.github/workflows/synthetic-database-recovery.yml` on the default branch. Register it via a separately approved default-branch change. A feature-branch push alone does not register it. With repository write access, select **Actions → Synthetic database recovery → Run workflow**, choose the reviewed feature branch and dispatch once. From a checkout configured for this repository the equivalent command is:

```sh
gh workflow run synthetic-database-recovery.yml --ref feature/database-backup-recovery
gh run list --workflow synthetic-database-recovery.yml --branch feature/database-backup-recovery --event workflow_dispatch --limit 5
```

Check the run's head commit against the approved commit. Inspect the run in the Actions UI. Record its URL, SHA, runner image version, duration and result before claiming hosted compatibility. [GitHub manual dispatch](https://docs.github.com/en/actions/how-tos/manage-workflow-runs/manually-run-a-workflow)

**Estimated use.** Budget 5–15 runner minutes per cold run, including image pulls. At $0.006 per billable standard Linux x64 minute this is about $0.03–$0.09, or about $0.18 for 30 billable minutes. Standard public-repository use is free. Private repository charges depend on remaining included usage and billing settings. Retries consume additional minutes. [GitHub runner pricing](https://docs.github.com/en/billing/reference/actions-runner-pricing) and [Actions billing](https://docs.github.com/en/billing/concepts/product-billing/github-actions)

**Local review result.** The installer downloaded, integrity-checked and version-checked both Linux packages under WSL. The workflow YAML and shell blocks parsed, and the helper-network and failed-export cleanup tests passed under Ubuntu. The local WSL socket was unavailable for this rehearsal. The revised three-test sequence passed on Windows with Docker Desktop in 140 seconds, including the recovered API matrix. The final run returned the same container, volume and network inventories. An earlier local run passed the functional checks but reported an inventory difference whose cause was not established. GitHub-hosted execution remains pending.

**Release cleanup investigation.** On Windows, the first Supabase CLI 3.4.0 database query left one 1,865,216-byte regular file named `.bun-3664513108-45b807af133cc17f.node` under the helper's inherited temp path. An unreachable loopback query reproduced the file before any database could answer. Its bytes also matched a contiguous region of the pinned executable. The earlier harness deleted its outer temporary directory without recording metadata; recreating that harness's directory did not pass the operator-only ACL check. The exporter now supplies its own private temp path for the CLI queries and dumps. It counts retained helper bytes against the scratch budget and unlinks the helper directory on success or failure. The corrected Windows rehearsal verified the private parent, zero remaining entries and subsequent removal of the parent. Unlinking is the documented cleanup guarantee.

Docker Desktop regenerated the daemon-managed `bridge` (local bridge driver, default-bridge flag, interface `docker0`, no labels). Two observed creation timestamps fell within seconds of daemon startup. The integration test compares exact container IDs, volume names and network IDs, substituting a stable identity only for this verified Desktop-managed network. A fixture-created or merely similarly named network receives no exception. The independent GitHub-hosted Ubuntu inventory still requires exact IDs for every network.
