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

## Require the delivery check on main

As the fork owner, open Settings > Rules > Rulesets. Choose New ruleset >
Import a ruleset and select the [personal main ruleset](../../delivery/examples/personal-main-ruleset.json)
from your checkout. If the fork already has this ruleset, edit it in place.
Select Active, target the default branch (main), and leave the bypass list empty.

Require a pull request with zero required approvals and leave "Require review
from Code Owners" unchecked for a single maintainer. Require the GitHub Actions
check `delivery quality-gates`, select **Require branches to be up to date
before merging**, and save. Existing forks need this change in GitHub even
after syncing the template. This check covers all registered apps. When main
advances, update the PR branch and wait for fresh results. On a PR into the fork's main, verify that a failed gate blocks merging.
Fix the failure on the same PR and confirm you can merge once checks pass.

### Refresh the template after changing the ruleset

Maintainers can export the reviewed rule from the rehearsal fork. From the
upstream checkout, set the source fork in the current shell and list its rules:

```bash
fork=OWNER/FORK
gh api "repos/$fork/rulesets?includes_parents=false" \
  --jq '.[] | [.id, .name, .enforcement] | @tsv'
```

Use the listed ID in the same shell. This exports an empty bypass list for the
personal template. Review the default branch target, zero approvals, code-owner
setting and required check before committing the file.

```bash
read -rp 'Ruleset ID: ' ruleset_id
(
  set -eo pipefail
  tmp=$(mktemp delivery/examples/.ruleset.XXXXXX)
  trap 'rm -f "$tmp"' EXIT
  gh api "repos/$fork/rulesets/$ruleset_id" \
    --jq '{name, target, enforcement, conditions, rules, bypass_actors: []}' |
    jq -e 'select(any(.rules[]; .type == "pull_request" and
      .parameters.required_approving_review_count == 0 and
      .parameters.require_code_owner_review == false))' > "$tmp"
  mv "$tmp" delivery/examples/personal-main-ruleset.json
)
```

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

In the fork owner's GitHub account, create a fine-grained personal access token.
Select only the fork and grant Contents and Pull requests read/write. In the
fork's Settings > Secrets and variables > Actions, add the repository secret
`DELIVERY_PR_TOKEN`. Adding this secret enables publication after a qualifying
application change is merged to the fork's main branch and passes checks.
The workflow uses its own GitHub token to push the image to GHCR.

To rehearse the automatic path, merge an application source change into the
fork's main. Alternatively, run delivery checks on main with publish_image
selected to request one build. With GitHub CLI:

```bash
gh workflow run delivery-validate.yaml --repo OWNER/FORK --ref main -f publish_image=true
```

Expect delivery checks, then delivery image and a dev release PR. The delivery
image run summary reports the publication decision. Repository variables are
optional. Set `DELIVERY_PUBLISH_ENABLED=false` to pause both publish paths.
Remove that override to resume with the configured secret. An explicit value
of true requires the secret. Runtime verification and prod remain opt-in.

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
