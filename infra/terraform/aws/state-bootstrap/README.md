# Terraform state foundation

Use this independent root to provision a shared, versioned state bucket. If your
team supplies the backend, configure the environment's private `.tfbackend`
directly. Routine environment teardown keeps the shared foundation.

## First installation in an empty account

The foundation uses local state by default. Keep its private inputs and state together.

### Lifecycle CLI

For local environment state, use the inventory defaults. For an existing S3
external bucket, select its inventory config_file and use `state-bootstrap
--env aws-dev --use-existing --bucket NAME --state-key KEY`. See the
[personal state lifecycle](PERSONAL_STATE.md) for SSE-KMS and template options. Run the ordinary
environment commands directly in either case.

For a new shared bucket, initialize the private inputs from the repository root:

```bash
python3 scripts/ops/cli.py state-bootstrap --env aws-dev --init-config
```

This copies `infra/terraform/aws/state-bootstrap/terraform.tfvars.example` to
`~/.local/state/startup-devops-baseline/state-bootstrap/<account>/<region>/bootstrap.tfvars`
if absent. Existing inputs are preserved. Edit the printed file to select a
globally unique bucket name, the region and the encryption mode (default SSE-S3).
In the inventory set the environment backend to `type: s3` and select its
`config_file`. Then run:

```bash
python3 scripts/ops/cli.py state-bootstrap --env aws-dev
```

When using an existing custom directory or a second foundation, pass
`--bootstrap-vars /path/to/bootstrap.tfvars` on every invocation.

The CLI previews a temporary Terraform plan and prints the next command.
Repeat with `--confirm <state-bucket-name>` to generate and apply a fresh plan. The command uses
`bootstrap.tfstate` beside the tfvars and writes dev's backend from the actual
Terraform outputs, including the KMS key when applicable. Back up this state.
Use a separate directory per independent foundation. After a verified migration, place bootstrap.s3.tfbackend beside bootstrap.tfvars
to select remote foundation state for all CLI calls using this directory. To export test from the same foundation (or retry a
file export after apply), select S3 and a distinct config_file for test and run:

```bash
python3 scripts/ops/cli.py state-bootstrap --env aws-test --export-only
```

The exporter reuses identical files and preserves differing files for review.
Each generated file can be passed directly to Terraform. Configure additional
native backend options in the private file as needed. Continue with the ordinary
environment lifecycle. The environment destroy command reports its backend.

### Direct Terraform

From the repository root, prepare a private directory for the native workflow:

```bash
umask 077
root=infra/terraform/aws/state-bootstrap
foundation_dir="$HOME/.local/state/startup-devops-baseline/state-bootstrap"
mkdir -p "$foundation_dir"
cp -n "$root/terraform.tfvars.example" "$foundation_dir/bootstrap.tfvars"
```

Set the bucket name, region and tags in the private tfvars. The new-install
example selects SSE-S3. Select your AWS profile and check the caller account,
then run the following from the same shell.

```bash
aws sts get-caller-identity
terraform -chdir="$root" init -backend-config="path=$foundation_dir/bootstrap.tfstate"
terraform -chdir="$root" plan -var-file="$foundation_dir/bootstrap.tfvars" -out="$foundation_dir/create.tfplan"
terraform -chdir="$root" apply "$foundation_dir/create.tfplan"
terraform -chdir="$root" output -json backend_configuration
```

Back up the bootstrap state privately and retain its tfvars. For each environment,
copy its output values into its own private backend file and set
`allowed_account_ids` to your account. Its first apply writes state directly to S3.

For both migration directions and reconnecting the CLI, see
[Personal state lifecycle](PERSONAL_STATE.md).

## Managed key alias on installation and upgrade

With managed-kms, omitting state_kms_alias derives the alias from the bucket.
For example, team-a.state becomes alias/team-a_state. A custom state_kms_alias
takes precedence. The backend still uses the key ARN.

Before upgrading an existing managed-kms foundation, read its current alias
with `terraform output -raw state_kms_alias` in its initialized root and backend.
Pin that exact value in the original bootstrap.tfvars before planning. For a
foundation that used the previous default, this is:

```hcl
state_kms_alias = "alias/startup-devops-baseline-terraform-state"
```

Check the plan for any unexpected alias replacement. If the previous apply
stopped before creating the alias, keep the partial state and preview with
the new default or an unused explicit alias.

## Existing foundations and encryption

For an existing installation, reopen the original state with its existing
backend settings and private tfvars. If bootstrap state already lives in S3, enable the override before the first
init on this version. In a fresh checkout, reconnect to the original bucket and key:

```bash
root=infra/terraform/aws/state-bootstrap
cp "$root/s3_override.tf.example" "$root/s3_override.tf"
terraform -chdir="$root" init -backend-config=/absolute/path/bootstrap.tfbackend
terraform -chdir="$root" state list
```

Verify the expected foundation resources before planning. Existing local
installations should continue to pass their original absolute state path to init.
The bucket provisioned by this root defaults to SSE-S3. Before planning an upgrade
of a foundation that created its own KMS key, set `state_encryption = "managed-kms"`
in the original private tfvars. Keep `existing-kms` and the original ARN when
using an external key. The managed key has `prevent_destroy`. An unexpected
plan to remove it stops planning. Restore the original selection and review
the plan for address moves without deletion or replacement.

| state_encryption | Encryption and ownership |
| --- | --- |
| sse-s3 | S3-managed encryption. Backend output omits kms_key_id. |
| managed-kms | This root manages the key and alias and outputs the key ARN. |
| existing-kms | Supply existing_kms_key_arn. The key owner manages its lifecycle and policy. |

For a custom state layout, set individual paths in `state_key_overrides` (for
example `{ dev = "team-a/dev/terraform.tfstate" }`). The backend outputs and
per-root IAM policies use the same paths, including the matching lock objects.
Changing a path on an existing installation selects another object. Coordinate
state migration and permissions for both paths before applying an IAM change.
Keep separate environments on distinct bucket/key pairs.

## Retiring a dedicated foundation

Environment destroy retains the backend. To retire a dedicated bucket, first
retire or migrate every consumer, including runtime identities and other teams.
Keep any required state history and stop writers. If bootstrap uses this bucket
for its own state, migrate it to a durable local backend in the initialized
checkout and verify the resource list before removing anything.

Preview the independent retirement operation from local foundation state:

```bash
python3 scripts/ops/cli.py state-bootstrap --env aws-dev --retire
```

Review the plan and repeat the printed command with the exact bucket name.
See [Personal state lifecycle](PERSONAL_STATE.md) for retirement checks.
