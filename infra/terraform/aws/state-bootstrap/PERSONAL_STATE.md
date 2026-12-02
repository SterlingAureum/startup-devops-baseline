# Personal Terraform state lifecycle

Environment state owns the workload. Foundation state owns the shared bucket,
its controls, its IAM policies and optionally a KMS key. Use one state per
root. Existing backend infrastructure supplied by another owner only needs an
environment .tfbackend. Use the CLI file generation mode below or supply your own file.

## Select the working state

Use the default local inventory to start without S3. To create a new bucket,
follow the [foundation setup](README.md). To connect an environment to an
existing bucket, select type s3 and config_file in its private inventory.
Use the correct environment key. A new environment can use an unused key.
For an existing deployment verify the resource list at its established key.

### Create a new bucket from arguments

Select the S3 backend and an unused config_file in your environment inventory.
For the first setup choose either the bootstrap.tfvars template workflow or the
argument workflow. The latter needs no manual tfvars editing:

```bash
python3 scripts/ops/cli.py state-bootstrap --env aws-dev --create-new --bucket YOUR_BUCKET
```

The default is SSE-S3. Add `--encryption managed-kms` to create a key and
alias, or `--encryption existing-kms --kms-key-id YOUR_KEY_ARN` to reuse a key.
The foundation uses the inventory region. Optional --project-name changes the
policy prefix; --state-key sets the selected stage's object key. Other roots
keep their Terraform defaults. For advanced settings, use the tfvars workflow.

The first argument-based run saves private inputs at the printed bootstrap.tfvars
path for retries, exports and retirement. It previews a plan. Review and run
the printed confirmation command to apply. If different inputs already exist,
use the existing file workflow; the CLI preserves those inputs. Each independent
foundation needs its own state and inputs directory.

### Connect to an externally managed bucket

Set terraform.backend.type to s3 and config_file to the desired file in the
selected inventory. Run this from the repository root, substituting the actual
bucket name and exact state object key:

```bash
python3 scripts/ops/cli.py state-bootstrap --env aws-dev --use-existing \
  --bucket YOUR_BUCKET --state-key YOUR_STATE_KEY
```

For SSE-KMS add `--kms-key-id YOUR_KEY_ARN`. The generator writes encrypt and
use_lockfile as true, uses the inventory AWS region unless --bucket-region is
supplied, and sets allowed_account_ids to the expected operator account.
It writes a private native .tfbackend and performs no AWS or Terraform calls.
An identical generated file can be reused. A differing file is preserved.
For additional native S3 options, edit the file directly and use the ordinary
environment commands. Confirm the exact key before opening an existing deployment.
For existing local state, complete the migration below before provisioning.

For a private copy of the editable dev/test example, run the same --use-existing
command without connection arguments. Review its placeholders before use.
Relative config_file paths resolve beside the inventory. Bootstrap state and
bootstrap.tfvars are unnecessary for either external-bucket operation.
For a bucket already owned by this project's foundation, use --export-only with
its original foundation inputs to obtain the stage values from Terraform outputs.

### Select the bootstrap backend

For bootstrap, the CLI uses bootstrap.tfstate beside its private tfvars.
After migration, placing bootstrap.s3.tfbackend in this same directory selects
S3 for every invocation, across dev and test using that foundation. Keep the
file there until a verified migration back. Preserve custom foundation directory
selection with --bootstrap-vars. This private file describes the backend of the
bootstrap root itself. The environment config_file is a separate file.

## Move an existing state

Stop other CLI runs, CI and native Terraform writers for this root. Use the
default workspace, the original AWS credentials/profile and a private checkout
of the same revision with the default local declaration. Keep the module tree
intact. Use a fresh private directory for each migration, in one shell:

```bash
umask 077
work=$(mktemp -d)
export TF_DATA_DIR="$work/data" TF_WORKSPACE=default
root=infra/terraform/aws/state-bootstrap
# For a workload use infra/terraform/aws/environments/dev (or test).
# Set these absolute paths to the actual private files for the selected root.
local_state=/absolute/path/to/bootstrap.tfstate
remote_cfg=/absolute/path/to/bootstrap.pending.tfbackend
tf() { terraform -chdir="$root" "$@"; }
```

For environment state, use the inventory's local state path and S3 config_file.
For bootstrap use the original state beside the private tfvars. Prepare the
pending backend file from backend_configuration.bootstrap in foundation outputs
(or backend-config/bootstrap.s3.tfbackend.example in the parent directory).
Set bucket, key, region, allowed_account_ids and, for SSE-KMS, the matching
kms_key_id. Keep use_lockfile enabled. No empty S3 object needs to be created.
Use a staging filename until migration succeeds.

### Local to S3

Verify the local file exists and the destination key is unused. If both sides
already contain state, inspect their lineage, serial and resources and resolve
ownership before proceeding. Use the same TF_DATA_DIR throughout.

```bash
tf init -backend-config="path=$local_state"
tf state pull > "$work/before.json"
tf state list > "$work/before.list"
# Stop here unless this lists the expected live resources.
cat "$work/before.list"
cp "$root/s3_override.tf.example" "$root/s3_override.tf"
tf init -migrate-state -backend-config="$remote_cfg"
tf state pull > "$work/after.json"
tf state list > "$work/after.list"
diff -u "$work/before.list" "$work/after.list"
jq '{lineage,serial}' "$work/before.json" "$work/after.json"
```

Verify a nonempty source snapshot, expected lineage and resources. Retain a
private backup and archive any still-populated local state outside the active
path. For bootstrap, copy the verified backend file next to bootstrap.tfvars as
bootstrap.s3.tfbackend. For an environment, set its inventory backend to s3 and
point config_file to the verified file. Leave the CLI checkout on its default
local declaration; the CLI activates the selected backend for its run. If using
the same checkout, remove only the s3_override.tf you created above after the
native verification. Unset TF_DATA_DIR and TF_WORKSPACE. Run state-bootstrap
for the foundation or plan for the environment and review the preview before apply.

### S3 to local

Start a fresh migration session as above. Set remote_cfg to the active remote
backend file. Confirm the destination local path is free (archive old snapshots
after identifying them). Reconnect to the source before changing backend type:

```bash
cp "$root/s3_override.tf.example" "$root/s3_override.tf"
tf init -backend-config="$remote_cfg"
tf state pull > "$work/before.json"
tf state list > "$work/before.list"
# Stop here unless this lists the expected live resources.
cat "$work/before.list"
rm "$root/s3_override.tf"
tf init -migrate-state -backend-config="path=$local_state"
tf state pull > "$work/after.json"
tf state list > "$work/after.list"
diff -u "$work/before.list" "$work/after.list"
jq '{lineage,serial}' "$work/before.json" "$work/after.json"
```

Verify lineage and the resource list. For bootstrap, archive the active
bootstrap.s3.tfbackend under a different filename and leave bootstrap.tfstate
at the CLI path. For the workload, select type local and the verified path in
the inventory. Unset TF_DATA_DIR and TF_WORKSPACE and preview with the CLI.
Retain private backups outside Git. Coordinate the switch with every writer;
older S3 versions may remain after migration.

## Retire the foundation

Stop all writers. Migrate or retire every consumer (including other environments
and runtime identities). Check retained resources before discarding a state.
For historical backups encrypted with the managed KMS key, verify recovery with
an independent key before retiring that managed key. Use the original local
foundation state and tfvars; migrate back first if needed.

```bash
python3 scripts/ops/cli.py state-bootstrap --env aws-dev --retire
```

Terraform displays a destroy plan. The CLI checks the managed bucket, policy
attachments and permissions boundary usage. It blocks on any object version,
delete marker or multipart upload. Review all contents in the S3 console with
Show versions enabled. Archive what you need and explicitly remove only data
whose consumers have retired or migrated. The command never empties the bucket.
Keep writers stopped through apply; the preflight reads are point-in-time checks.

Repeat the printed command with --confirm BUCKET to generate and apply a fresh
plan. Managed KMS key deletion has a 30-day window. Existing KMS keys supplied
by ARN remain with their owner. Local configuration and state files remain.
If interrupted, inspect the updated local state and preview again. A partial
foundation missing its bucket or identity outputs needs native Terraform review.
