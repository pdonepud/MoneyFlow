# Stage D disposable acceptance

This branch is a test fixture for Stage C commit `00370e1decf57a601c3c3d06108c840886217f6a`. Keep it out of PR #6 and never merge it. Its root Vercel config disables automatic Git deployments for commits carrying the fixture. It replaces the already-registered `.github/workflows/synthetic-database-recovery.yml` **only on this branch**. Dispatch by filename and exact ref. No change to the default branch is needed.

## Runner tests

Obtain separate approval for the exact harness SHA, refs, dispatches, and cancellation before execution. Read back the PR head, main and harness tip. Check that no other workflow on these refs will deploy, debug is off and the Docker/Ubuntu package pins are still approved. In a private operator terminal set:

```powershell
$r = 'pdonepud/MoneyFlow'
$b = 'feature/disposable-production-backup-acceptance'
$w = 'synthetic-database-recovery.yml'
```

Run these one at a time, after approval. Record each returned run ID, head SHA, event and attempt.

| Case | Command | Required evidence |
| --- | --- | --- |
| Runner | `gh workflow run $w -R $r --ref $b -f scenario=runtime` | All runtime steps succeed. Verify the package, binary, image and wheel checks, tmpfs checks, positive synthetic producer and negative regressions, empty scratch, workspace removal and matching Docker inventories. |
| Failure | Same command with `scenario=failure` | Witness creation succeeds. Only the injected failure step fails, with exit 23. The always-run cleanup succeeds with both inventory and removal evidence. Job conclusion is failure. |
| Cancellation | Same command with `scenario=cancel` | Wait until the witnesses exist and **Await approved cancellation** is running. Use `gh run cancel $id -R $r` for that run. Require cancelled conclusion and inspect the cleanup step and both evidence messages. Timeout exit 24 is a failed experiment. If termination prevents readback, record cleanup as unverified and VM disposal as the final boundary. |

The adapter checks the reviewed runner and installer blobs, then labels preparation checks in temporary copies. On the disposable branch it substitutes the allowed branch literal and selects a private Python runtime. The GitHub event and SHA guards, host OpenSSH and Docker binary checks, Docker image digest, mount checks and cleanup still run. Stop on package or host verification failure.

### Private Python on Ubuntu 24.04 AMD64

Run 51712402360 reached the Python executable comparison on image 20261129.29.1. Its Python package was revision `.17`; Stage C pins `.19`. The disposable installer extracts the four matching Ubuntu Python packages and their native runtime libraries into `$MF_ROOT/python`. The 18 archive paths and SHA-256 values are in `scripts/database/stage_d_python.lock`. Downloads use the Ubuntu snapshot dated 2026-12-23 00:00 UTC. Extraction uses `dpkg-deb` as the runner user. The original Stage C archive check independently compares the selected interpreter ELF to the pinned minimal package.

The launcher starts the private glibc loader with the private library directory. Preparation checks ELF dependency resolution for CPython and every standard extension. The SDK venv verifies the launcher, base and SDK prefixes, import paths, CPython ABI and executable mappings before pip and after installing the locked wheels. The installed Docker shim and the witness lookup also use this SDK. The kernel, Bash, system TLS trust configuration, network services and Docker Engine remain host dependencies. The private runtime and SDK share the existing job-root cleanup. A missing archive, hash mismatch or unsupported loader layout blocks preparation.

The synthetic producer exercises the original phase entry point with in-process disposable public pins. A fixed fake CLI answers project queries and requests three digest-pinned Docker helpers, each emitting fixed SQL. The job decrypts and checks the SQL. R2 requests are in memory. The Stage C regressions exercise policy and signer mismatch, wrong private key, interrupted export, failed PUT, corrupted readback, credential isolation and completion-record-last publication. PR #6 still uses the system interpreter for policy, signer and export. A future production change needs its own review of those three workflow entry points as well as runner preparation, upload and the Docker shim.

## Approval and ref denial

This is a separate experiment. First obtain explicit approval to create and later remove **only** the environment `disposable-production-backup-acceptance`, its canary, the temporary denied branch and tag, and a disposable PR targeting the harness branch. Keep the production environment untouched. Avoid dispatching the gate before configuring the mirror; GitHub can create missing environments implicitly.

1. Independently read back Stage B. On the disposable mirror select exactly one branch rule, the literal harness branch, and zero tags. Set sole reviewer `pdonepud`, self-review allowed, and admin bypass disabled. Verify saved rules, including the bypass UI checkbox. Set only `MF_STAGE_D_CANARY` to a newly generated disposable random ASCII value of at least 32 characters and `MF_STAGE_D_CANARY_SHA256` to its lowercase hex SHA-256 (exact bytes, no newline). Verify these names are absent at repository and inherited organization scopes. Record only the configuration and public digest. Never reuse a production secret.
2. Dispatch `gh workflow run $w -R $r --ref $b -f scenario=gate`. Record the observer's actual event/ref, the pending review for the mirror, and that the gate has no executed runner steps before approval. Approve only this allowed ref through GitHub as the owner. The digest check must pass. The gate has no checkout, no job outputs, no deployment object and an empty token permission set.
3. With separate ref authorization, create `test/stage-d-denied` at the reviewed harness tree with a harmless docs-only difference for the disposable PR, retaining the Vercel opt-out. Dispatch the same gate on that branch. Separately create a lightweight tag named exactly like the allowed harness branch at the harness commit. Dispatch with the fully qualified `refs/tags/feature/disposable-production-backup-acceptance`. Verify the observer reports the **tag**. Ambiguous dispatch, skipped job or a different observed ref is inconclusive.
4. With separate PR approval, open the disposable PR from the denied branch **into the harness branch**, with the reviewed probe workflow unchanged. Its opened event runs the environment probe without checking out PR code. Record the observer's actual `refs/pull/.../merge` and event. Close without merging after evidence collection.
5. For **each** denied ref require GitHub's environmental branch/tag rejection and zero executed gate steps. A missing secret or an ordinary job failure is insufficient. If a denied ref reaches pending review, do not approve. If a denied job starts, exit 31 flags unexpected runner allocation and exit 32 flags availability of the canary. Stop, preserve evidence and revoke the disposable canary under its cleanup approval. These mirror results, plus production settings readback, do not constitute a live approval test on production main.

## Evidence and cleanup

Before each run check that the tested ref has zero Actions caches; avoid unrelated activity on it. After completion, from the checked-out harness run the following with the actual run ID, attempt, verified head SHA and observed full ref. For PRs use the run API's head SHA and the observer's merge ref. Use the operator's private terminal and add `--gate` for every mirror run.

```text
python -B scripts/database/stage_d_audit.py RUN_ID ATTEMPT HEAD_SHA FULL_REF
```

The auditor scans every archived log entry in memory for recognizable private-key records and the known synthetic canaries in plain, base64 and hex forms. The optional hidden prompt is for the disposable canary only. It requires zero run artifacts and zero caches on the tested ref. A missing archive, wrong run identity, nonzero inventories, unexpected step, or marker match blocks acceptance. Check all rerun attempts. Never paste raw failed logs into a PR or chat. Audit step conclusions, ensure the only published checkout outputs are its normal public commit/ref metadata, and verify there are no declared job outputs, cache or artifact steps. Runner code checks its output and summary files; GitHub does not provide a complete independent dump of arbitrary step outputs. Masked bytes, arbitrary transformations, fragments and a terminated runner's memory cannot be exhaustively audited.

Keep a sanitized record of the verified SHA, run IDs, observed refs, review and rejection evidence, job/cleanup outcomes, audit counts and any missing evidence. After the authorized tests remove the temporary canary/configuration, disposable environment and approved test refs/PR, checking their exact identities first. Preserve PR #6, its head, main, all production materials and production settings. Stage D stays pending until the hosted cases, evidence review and disposable cleanup are complete.

The disposable branch `test/stage-d-denied` carries this documentation change for the environment policy tests.
