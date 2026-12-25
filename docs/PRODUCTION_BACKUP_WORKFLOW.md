# Manual production database backup

`.github/workflows/production-database-backup.yml` runs only on an explicit dispatch of `main` in `pdonepud/MoneyFlow`. It takes no inputs. The job checks out the triggering commit and requests the fixed `production-backup` environment and read-only contents permission. Production activation requires separate approval.

## Protected configuration

Use environment-level configuration only. The table gives the exact GitHub names. Supply secrets through a separately approved private provisioning procedure. Never pass secret values as CLI arguments or paste them into a workflow, repository file, ticket or chat.

| GitHub type | Name | Value and required access |
| --- | --- | --- |
| Variable | `MF_POLICY_V001_B64` | Standard single-line base64 of the **exact bytes** of the independently stored policy.json, including its final LF. The job pins SHA-256 `9cb65bda90386b6b27a66292d8dbb2c7feadb0ae1b786199003ab365341d97b5`. Base64 preserves the file bytes across interfaces. |
| Variable | `MF_R2_ACCOUNT_ID` | Independently confirmed Cloudflare account ID for the private `moneyflow-backups` bucket, 32 lowercase hexadecimal characters. |
| Secret | `MF_SIGNER_V002_B64` | Single-line standard base64 of the dedicated unattended OpenSSH Ed25519 private key file. Treat the encoded value as the private key. Keep its passphrase-encrypted custody copy offline. The job derives its public key with an empty passphrase and compares it with the policy key whose SHA-256 fingerprint is `SHA256:a41+fht9YFmI+a6XWhSIRCX9qvmJ6UUgFw71kQqQKa4`. |
| Secret | `MF_SUPABASE_ACCESS_TOKEN` | Dedicated CLI management credential limited to the intended production project wherever supported. Permit only linked-project connection discovery and metadata operations needed by CLI 3.4.0. Verify the actual available scope and organization access before approval. |
| Secret | `MF_SUPABASE_DB_PASSWORD` | Password for the pinned project's supported CLI export connection. It must be able to read catalog/permissions, roles, schema and complete data including Auth and RLS-protected rows. Verify effective grants and document any unavoidable owner-level privileges before provisioning. |
| Secrets | `MF_R2_WRITER_ID`, `MF_R2_WRITER_SECRET` | S3-compatible key ID and secret for a bucket-scoped **Object Read & Write** identity. |
| Secrets | `MF_R2_READER_ID`, `MF_R2_READER_SECRET` | Different S3-compatible key ID and secret for a separate bucket-scoped **Object Read Only** identity. Neither identity needs administration permissions. |

The independent paper checksum, approved hosted reference, age v001 recipient, and signer v002 public record remain the recovery authority. Only the public policy goes to the runner. Keep the age private identity, both recovery passphrases, signer custody passphrase, and any abandoned signer out of GitHub. The environment owner must independently confirm account and token scopes. A successful R2 read cannot establish a token's permission ceiling.

## Activation and execution

1. Obtain separate approval for publication and for hosted disposable tests. Complete those tests on a credential-free setup with disposable pins, simulated endpoints or a separately authorized synthetic destination. Verify approval and ref denial, invalid signer, interrupted export, readback mismatch, cancellation, cleanup and log handling before provisioning anything. Keep the production constants and destination fixed.
2. Review the complete workflows at the intended SHA. Both existing jobs (MoneyFlow CI and Synthetic database recovery) omit the production environment. Environment eligibility applies to **any** workflow on an eligible ref. Check for new jobs referencing this environment and for privileged PR triggers or untrusted code, artifacts and caches before each approval.
3. Read back the Stage B ruleset, main-only branch rule, absence of tag rules, owner reviewer, allowed self-review, disabled admin bypass, and read-only token defaults. Confirm debug logging is off. A moving runner image may fail a package comparison. Review the new package version and digest and repeat disposable validation before updating a pin.
4. Obtain explicit production credential and access approval, confirm current credential expiry, the private bucket's 30-day lock and expiry for `completed/`, the approved project and R2 account, and a quiet export window. An operator must separately approve each manual run in the environment. There is no schedule.
5. After these prerequisites, select **Production database backup → Run workflow → main** and verify the waiting run's SHA before approving. Record the nonsecret object path and ciphertext SHA-256 from the verified publication line in the independent recovery inventory. A failed or cancelled run with ambiguous publication status requires reconciliation by an authorized operator before recording completion.

## Runtime and cleanup

The Ubuntu 24.04 x64 hosted VM verifies checkout by commit, Supabase CLI 3.4.0 by npm SHA-512, age 1.3.2 by release SHA-256, and the R2 SDK wheels by version and SHA-256. Before accepting credentials, the runner compares its Python, ssh-keygen, Docker client and daemon executable bytes with the hash-pinned AMD64 packages in `production_runner.sh`. The host OS, shared libraries, runner agent and control plane remain trusted. Host tools are never downgraded to pass a comparison.

Each sensitive phase uses a distinct step environment. The entry point removes inherited environment settings, sets a private HOME and TMPDIR and disables SDK logging. Only the export CLI receives the Supabase credentials. The producer writes the signer once with exclusive creation and mode 0600. It verifies the derived key before export, rechecks the public policy before transfer and removes the private key when export exits. Only the upload phase receives R2 credentials. The interactive R2 command still requires a private terminal.

The runner disables swap and core dumps for sensitive steps and uses a private mode-0700, 2 GiB non-swappable tmpfs for the CLI home, signer, SQL, ZIP, objects and readback. The existing limits are 384 MiB per member, 512 MiB aggregate/ciphertext and 2 GiB scratch, subject to free space and recovery overhead. The CLI's PostgreSQL 17.12.0.002 dump helper runs by digest with pulls disabled, a read-only root, a bounded temporary filesystem and Docker logging disabled. The wrapper passes the database password to the dump shell over stdin so Docker does not save it in the container configuration. The daemon and privileged host processes remain inside the credential trust boundary. Use only the disposable hosted VM. The SDK and CLI use separate processes.

The exporter checks the source permissions and catalog, encrypts to the pinned recipient, signs in namespace `moneyflow.database-backup.v1` and verifies with principal `moneyflow-backup`. Exports use separate snapshots. Upload uses unique `completed/<uuid>/` names and conditional writes. It verifies the local signed ciphertext, uploads the ciphertext, downloads it through the independent reader, compares SHA-256, then uploads the signed manifest. A partial ciphertext has no completion record and is subject to the bucket lock. There are no workflow artifacts, Actions caches or secret-bearing outputs.

The setup trap and always-run cleanup remove job-labelled helper containers and their anonymous volumes, unmount the tmpfs and remove the job directory. Abrupt runner loss can preclude cleanup commands. Hosted VM disposal is the final boundary. A cancellation after the final PUT can leave a valid completed object even if the workflow reports cancellation.

## Rollback and rotation

Disable this workflow first and cancel pending approvals. Inspect active runs and reconcile their object paths before retrying. If credential exposure is suspected, revoke the affected Supabase/R2 credentials and withdraw signer trust under the independent compromise procedure. Removing GitHub secrets alone does not revoke external credentials. Preserve locked objects, historical public policies and recovery evidence. Replace a signing or encryption identity only through a separately approved, independently recorded policy version and reviewed pin change. Restore the workflow by reviewed PR and repeat disposable verification before re-enabling. Keep the Stage B environment and ruleset protections in place during rollback.
