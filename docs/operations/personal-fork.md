# First release from a personal GitHub fork

This rehearsal uses a fresh public fork, its main branch, a fresh aws-dev
environment, local Terraform state and the database-free demo. Run AWS commands
from your workstation with your operator profile. Actions builds an image and
opens a PR in the fork. Argo CD deploys the merged Git revision. The cluster
does not need an Actions AWS identity or a self-hosted runner for this path.

## Point GitOps at the fork

Clone your fork as origin. Enable workflows in the fork's Actions tab if
prompted. From the project root, with the project Python dependencies installed:

```bash
python3 scripts/delivery/prepare_personal_fork.py --dry-run
python3 scripts/delivery/prepare_personal_fork.py
git diff -- .github/CODEOWNERS clusters config/environments.example.yaml infra/terraform/aws/runtime-identities/terraform.tfvars.example
```

For an organization fork, pass --codeowner @org/team or @user with write access
to the preparation command. Personal forks default to their owner's handle.
Set both PR selectors to the fork: base is the fork main branch and head is
your branch in the fork. With gh, specify --repo OWNER/FORK --base main.
GitHub reads CODEOWNERS from the base branch, so the first setup PR can still
show the inherited reviewer. A workflow approval for a cross-fork PR is a
separate decision made by a maintainer of the base repository.

Commit those changes to the fork and merge them into its main branch before
deploying. CI renders local, dev, test and prod declarations when checking
an application change, so their first-party Git sources all need the fork URL.
The helper also aligns the runtime identity example with the fork for CI.
Runtime identity creation remains opt-in. External chart repositories and
the previously published image digest retain
their original provenance. Repeating the helper on the same checkout lists zero
changes. It only edits the local checkout.

## Create and access aws-dev

```bash
python3 scripts/ops/cli.py init-config --env aws-dev
```

Review the two private files printed by the CLI. In environments.yaml, select
your AWS account and profile. Keep the aws-dev local backend and database mode
`none`. In aws-dev.tfvars set your restricted EKS access CIDRs. A newly initialized
file already selects the following endpoint. For an older private file, select
it explicitly when preparing a fresh database-free environment:

```hcl
demo_endpoint_mode = "alb-http"
```

This personal profile uses the public ALB DNS name over plain HTTP. Use it for
the disposable demo. Terraform skips the hosted-zone lookup and certificate.
The standard HTTPS mode continues to use the configured domain and certificate.
Choose the endpoint before creating the environment. To rehearse CNPG or an
Actions runtime verifier use the standard profile.

```bash
python3 scripts/ops/cli.py preflight --env aws-dev --check-inputs
python3 scripts/ops/cli.py up --env aws-dev
python3 scripts/ops/cli.py up --env aws-dev --confirm startup-devops-baseline-dev
```

In preflight check gitops_repository, demo_endpoint_mode and gitops_root.
Expect the fork, alb-http and clusters/aws/profiles/dev-alb-http/root-app.yaml.
The first up previews the infrastructure. The confirmed up creates the
resources and prints a dedicated kubeconfig and an HTTP /version URL. Open
that URL and record the starting version. The initial workload uses the
public image pinned in apps/demo-api/helm/values/releases/aws-dev.yaml.
If that image is unavailable, publish and merge the fork image below first.

## Release one image

Use a GitHub CLI login with permission to manage Actions secrets and variables
on the fork. Replace YOUR-LOGIN with the fork owner and adjust the repository
name if you renamed it. Check the displayed target before writing settings.

```bash
fork=YOUR-LOGIN/startup-devops-baseline
gh repo view "$fork" --json nameWithOwner,isFork,visibility,defaultBranchRef
```

Create a fine-grained personal access token restricted to this fork, with
Contents and Pull requests read/write for the existing release PR writer.
Set the token at the interactive prompt. Apply the repository variables from
the supplied file and inspect the resulting settings.

```bash
gh secret set DELIVERY_PR_TOKEN --repo "$fork"
gh variable set --repo "$fork" --env-file delivery/standard/personal-publish.env.example
gh variable list --repo "$fork"
gh workflow run delivery-validate.yaml --repo "$fork" --ref main -f publish_image=true
```

Expect delivery checks, followed by delivery image and a dev release PR. The
variable file enables publication and sets the runtime and prod switches to
false. The publish job uses its GitHub workflow token for GHCR. An ordinary
app source change merged to main also exercises this route.

Before merging the release PR, check that it changes only the aws-dev release
file and that the image and source repository belong to the fork. For a newly
published GHCR package, open its package settings and make the demo image
public if needed. Verify the exact image reference in the PR is accessible
from a client without GHCR credentials. The first publication defaults to a
private package even on a public repository.

Merge the green PR into the fork's main. Set the dedicated kubeconfig from the same inventory for the following checks.
Run with the same configured AWS credentials used by up. The Application
must report the merge revision, Synced and Healthy. Check the Rollout phase,
its image digest, the new AnalysisRun and the updated /version response.

```bash
export KUBECONFIG="$(python3 scripts/ops/cli.py show --env aws-dev | jq -er .paths.kubeconfig)"
kubectl -n argocd get application demo-api-aws-dev \
  -o 'custom-columns=REVISION:.status.sync.revision,SYNC:.status.sync.status,HEALTH:.status.health.status'
kubectl -n startup-apps get rollout demo-api \
  -o 'custom-columns=PHASE:.status.phase,IMAGE:.spec.template.spec.containers[0].image'
kubectl -n startup-apps get analysisruns --sort-by=.metadata.creationTimestamp
```

A successful image workflow proves publication. A successful AnalysisRun,
a healthy Rollout at the PR digest and a matching /version response verify
the release in this cluster.

## Destroy

```bash
python3 scripts/ops/cli.py destroy --env aws-dev
python3 scripts/ops/cli.py destroy --env aws-dev --confirm startup-devops-baseline-dev
```

Review the preview before confirming. The destroy uses the selected state and
the existing ownership checks for EKS, its VPC and the ALB. GitHub variables,
the release token, the GHCR package and the fork are outside that lifecycle.
To stop publication, set DELIVERY_PUBLISH_ENABLED to false. Remove the fork
secret and revoke its token when the release automation is retired.
