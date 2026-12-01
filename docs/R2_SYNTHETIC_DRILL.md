# Operator procedure for a synthetic R2 round trip

Run each block from the outer MoneyFlow repository root in a separate, unrecorded local PowerShell terminal under your control. Stop at any error. Use the prepared, quiescent synthetic local Supabase fixture, pinned binaries and cached Docker images from the [recovery runbook](DATABASE_BACKUP_AND_RECOVERY.md). Start with its approved synthetic signer, recipient, private age identity, independent trust policy and private encrypted scratch. Use fresh filenames and existing private directories outside synchronized storage. Replace the example paths and project ID with your fixture values.

The transfer command requires boto3 with botocore supporting PutObject IfNoneMatch and the request/response checksum configuration options. After dependency installation is approved, create a dedicated environment on trusted private storage. The commands below use the boto3 and botocore versions validated offline for Phase 1. Record the installed versions in the drill inventory.

```powershell
python -m venv C:\Recovery\r2-env
if ($LASTEXITCODE) { throw 'Environment setup failed' }
$py = 'C:\Recovery\r2-env\Scripts\python.exe'
& $py -m pip install 'boto3==1.40.0' 'botocore==1.40.76'
if ($LASTEXITCODE) { throw 'SDK installation failed' }
& $py -m pip show boto3 botocore
```

Create a fresh signed backup. Verify the policy path and source independently. Record the checksum printed by the producer in private trusted inventory.

```powershell
$account = Read-Host 'Cloudflare account ID (public identifier)'
$policy = 'C:\Recovery\trust\fixture.json'
$source = 'C:\Recovery\objects\r2-synthetic.age'
$download = 'C:\Recovery\downloads\r2-synthetic.age'
$receipt = 'C:\Recovery\trust\r2-synthetic.target.json'
$env:MONEYFLOW_AGE_RECIPIENT = (Get-Content -Raw -LiteralPath $policy | ConvertFrom-Json).recipient
& $py -B scripts/database/backup.py --local-project my-fixture --workdir C:\Recovery\source --output $source --policy $policy --signing-key C:\Recovery\keys\producer.mf-signing-key
if ($LASTEXITCODE) { throw 'Backup failed' }
$sha = Read-Host 'Ciphertext SHA-256 from trusted producer inventory'
```

Upload before the temporary credentials expire on December 6, 2026. At the hidden Writer prompts enter the S3 access key ID and secret for Object Read & Write. At the Read-only prompts use the separate Object Read Only pair. Enter these only into the running transfer program. Record the Run path immediately for cleanup, even if the upload fails. Require the final Verified upload line.

```powershell
$transfer = 'scripts/database/r2_backup.py'
& $py -B $transfer upload --account $account --prefix synthetic --archive $source --policy $policy --sha256 $sha
if ($LASTEXITCODE) { throw 'Upload incomplete; retain run path for investigation and cleanup' }
$id = Read-Host '32-character run ID after synthetic/ from trusted inventory'
& $py -B $transfer download --account $account --prefix synthetic --id $id --archive $download --policy $policy --sha256 $sha
if ($LASTEXITCODE) { throw 'Read-only download or verification failed' }
```

The second invocation prompts only for the reader. Require Verified download. Provision a fresh disconnected target. Inspect the container, exact volume, project and full ID independently using the recovery runbook before approval.

```powershell
& $py -B scripts/database/recovery_target.py --receipt $receipt
if ($LASTEXITCODE) { throw 'Provisioning failed' }
$project = Read-Host 'Reviewed disposable target project'
$cid = Read-Host 'Reviewed full disposable container ID'
& $py -B scripts/database/recover.py --project $project --approve-disposable $cid --receipt $receipt --backup $download --sha256 $sha --policy $policy --identity C:\Recovery\keys\age-identity.txt
if ($LASTEXITCODE) { throw 'Recovery failed; discard the claimed target' }
```

Record the recovery result. Run cleanup using the exact synthetic run ID, including for interrupted uploads. This uses the writer's hidden prompts and deletes the completion record first. Repeat this command if interrupted. Verify both objects are absent using the operator bucket view.

```powershell
& $py -B $transfer cleanup --account $account --prefix synthetic --id $id
if ($LASTEXITCODE) { throw 'Synthetic object cleanup failed' }
```

Inspect the specific container mounts with `docker inspect $cid`. Remove the reviewed disposable container with `docker rm -f $cid`, then remove its reviewed, exact volume with `docker volume rm <exact-volume-name>`. Remove the two local .age files, their adjacent .manifest.json files and the disposable target receipt by exact path after recording acceptance. Inspect the private scratch directory for this run's leftovers after abrupt termination. Retain the independently held trust policy, keys and drill inventory.
