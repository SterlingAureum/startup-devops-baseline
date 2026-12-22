# Current delivery workflow

The delivery workflows implement checks, image publication, runtime verification,
promotion and dev rollback. Manual rehearsals exercise report handoff and a two-revision kind deployment.
The old
`DELIVERY_FLOW_ENABLED` switch has no effect; disabling a current feature never
restores an old workflow.

## Checks and routing

`delivery checks` starts on PRs, main pushes and manual dispatch. The final
required check is **delivery quality-gates**. It requires the router, current
repository checks/secret scan, template comparison for the event commit and
unit tests, plus every applicable app test,
render, platform or Terraform job. PRs always check promotion policy. A required
job that is skipped, failed or cancelled cannot pass the aggregate.

`config.json` defines application, IaC, platform and shared tooling paths. Mixed
changes combine checks; unknown code/config paths run the full current checks.
For catalog edits limited to `application.merge_policy` and `additional_apps`,
the router validates the policy and selects the changed app registrations.
Changes to shared catalog settings still run the full checks. The
[per-app trigger table](../examples/personal-app.md#what-triggers-a-release)
covers first publication, policy edits and manifest-only changes.
Ordinary documentation and `archive/` changes do not rebuild the app or replay
historical validators. Repository syntax/entrypoint checks, tests and secret
scanning still run. Archives are included in secret scanning.

For an offline review of versioned shared templates, see
[Check shared template versions](../examples/template-integrity/README.md).
The example is isolated from the active application roots and requires no
per-app lock fields. New shared versions stay closed during the rollout.
The [shared repository profile](../examples/template-integrity/protection.md)
pairs `delivery quality-gates` and `delivery template-integrity` with
independent code-owner review. A separately operated GitHub App is optional.
The personal ruleset stays unchanged. The generator and audit run offline.

### Additional Kustomize applications

For a personal fork, follow [Add and release your app](../examples/personal-app.md).
Register target manifests in `apps/<app>/delivery.json`. For an
[image built elsewhere](../examples/personal-app.md#use-an-image-built-elsewhere),
only `deployments` is required. Add `source_check` to run a source command
in this repository. Enabling `publish` requires that command.
The standard demo can also select
`application.merge_policy` in this catalog for its generated dev PRs
(default `manual`). Promotions to other environments retain manual review.

Operator configuration, lifecycle scripts, example helpers and ops tests use
the mandatory repository and unit jobs. The unit job runs offline preflight
for each entry in the example inventory. Mixed diffs also run the checks
selected by the other changed paths. Workflow names and required check names
are unchanged by the lifecycle entrypoint split.

### Inspect expected workloads offline

From a Git checkout with PyYAML, Helm and kubectl installed, run:

```bash
python3 scripts/delivery/flow.py runtime-plan
python3 scripts/delivery/flow.py runtime-plan --app demo-api --environment local
python3 scripts/delivery/flow.py runtime-plan --environment aws-dev \
  --profile clusters/aws/profiles/dev-alb-http
```

The command renders the checked-out files locally. It makes no cluster queries,
creates no resources and requests no image publication or promotion. Use
`bindings` to compare registrations with a PR base. Use `runtime-plan` to see
the expected workload and image for each matching child Application.

- `registered_apps` lists the entire catalog, including apps awaiting attachment.
  `targets` contains only matching bindings. A requested app with no matching
  binding exits nonzero. Use the full root source path for `--profile`.
- `environment` is the consumer. A single environment can have several alternative
  profiles, including temporary database preparation roots. Listing a profile
  does not imply that a cluster exists or that the profile is active.
- `publish_target` identifies the dev publisher writing the selected input.
  A local child can share the dev manifest. An independent test release or
  a Helm chart using local defaults has no direct dev publisher.
- `gitops_revision` is the clean checkout SHA. It is null for pending edits,
  untracked files or a changing HEAD. Write redirected output outside the
  checkout. `target_revision` is the Git ref declared in the source.
  `source_commit` identifies the image source when supplied by the standard
  chart. It is null for additional apps.
- `image.reference` is the exact rendered container reference. A tag-only
  local Helm image has a null digest. The standard adapter accepts one
  Deployment or Rollout. Additional apps require one Deployment. On a
  published path, its name, container and effective image must match the
  registered manifest. A different Kustomize image override fails inspection.

For a pinned local deployment, inspect the corresponding checkout. Local CLI
overrides and live Pod image IDs require separate runtime checks. This JSON
cannot be used as a passing promotion report.

### Verify a running workload

Use a clean checkout of the intended GitOps commit. The verifier renders
the selected plan from that checkout and reads Kubernetes using an explicit
kubeconfig file and context. It accepts no saved plan as input. Keep patches,
reports and unrelated working files outside the checkout.

For a local deployment, run this in the repository that owns the GitOps root.
The example assumes the default kind cluster. Compare the synced SHA with your checkout.

```bash
KCFG="$HOME/.kube/startup-devops-baseline/startup-devops-baseline.yaml"
CTX=kind-startup-devops-baseline
git rev-parse HEAD
kubectl --kubeconfig "$KCFG" --context "$CTX" -n argocd \
  get application startup-devops-root -o jsonpath='{.status.sync.revision}{"\n"}'
python3 scripts/delivery/runtime_verify.py --app demo-api --environment local \
  --kubeconfig "$KCFG" --context "$CTX" --timeout 90
```

Local checks accept the catalog base branch, the declared root ref or the
checkout SHA by default. Use `--target-revision main` to require that exact
tracking configuration. For a feature branch or tag, pass its name with
`--target-revision`. This option checks the Argo CD source and does not
select a different checkout. Root and child must agree on the ref and both
must be Synced at the clean checkout SHA. The report includes the accepted
refs and the observed target and sync revisions. To also check remote
freshness, run `python3 scripts/ops/cli.py verify --env local`.

A pinned local image override that changes the rendered
reference needs its own matching GitOps input. Tag-only images cannot pass
this digest check.

For a personal HTTP dev deployment with an additional app, set KCFG and CTX
to the dedicated AWS kubeconfig path and context printed by the operator CLI.
Use the actual root source path from the cluster.

```bash
python3 scripts/delivery/runtime_verify.py --app echo-api --environment aws-dev \
  --profile clusters/aws/profiles/dev-alb-http --kubeconfig "$KCFG" --context "$CTX"
```

- Select a single app and consuming environment. If several profiles match,
  pass the exact root path with `--profile`. The context selects the cluster.
- Required access is get on both Argo CD Applications and the selected
  Deployment or Rollout, plus list on ReplicaSets and Pods in its namespace.
  By default the command only reads resources. It never changes a context,
  syncs an app, advances a canary or creates a release.
- Root and child must reconcile the checkout SHA and track the expected
  resources. Only the selected child must be Healthy. Cloud sources must
  track the configured ref and reject local ref overrides.
- The controller must observe the generation and all desired replicas must be
  updated, ready and available. Rollouts must be stable and unpaused.
  The verifier uses matchLabels selectors, checks controller UIDs through
  ReplicaSets, and verifies the target container of every active Pod.
  Overlapping selectors and zero replicas cannot establish a passing result.
- A published image may come from an external registry. The reference in the
  Pod spec and the digest reported by the runtime must match the plan. When
  an image index, platform manifest or image configuration has a different
  digest, the command fails to confirm the image. It does not resolve registry
  metadata. Default checks need no application source checkout, HTTP endpoint or Prometheus.
- Default behavior is one sample. `--timeout` adds a retry window in seconds
  for pending reconciliation. Individual API reads have their own timeouts.
  Identity mismatches fail immediately. Rerun on a matching checkout if the
  branch moves. JSON goes to stdout and progress to stderr. Exit zero means
  the workload passed. The report cannot authorize promotion. The existing
  delivery runtime workflow retains its receipt, HTTP and metrics requirements.

### Optional HTTP and metric checks

Start with `flow.py runtime-plan --environment local`. Each target's `http`
section comes from the rendered workload and Service. A null value means
that no unique supported route was found. Workload-only verification remains
available. The optional checks use the same clean checkout and explicit
cluster selection as the workload check.

```bash
python3 scripts/delivery/runtime_verify.py --app demo-api --environment local \
  --kubeconfig "$HOME/.kube/startup-devops-baseline/startup-devops-baseline.yaml" \
  --context kind-startup-devops-baseline --timeout 120 \
  --http --expect-json status=ready --metric demo_api_http_requests_total
```

- `--http` sends a GET through the Kubernetes Service proxy after workload
  and image verification. It uses the selected container's HTTP readiness
  path and one matching named TCP Service port. A Rollout with a stable
  Service uses that Service. Custom hosts, headers, query strings, HTTPS
  and ambiguous routes are outside this check.
- `--expect-json FIELD=VALUE` requires a matching top-level string in the
  readiness response. Omit this for a plain-text or empty response.
- `--metric NAME` uses the unique plain HTTP path from a matching rendered
  ServiceMonitor on the same port. It checks for a sample with that exact
  name. Zero is valid. Comments alone do not count. Both options require
  `--http`. Use public probe data only. Supply no credentials.
- The selected identity also needs `get` on `services` and `services/proxy`
  and `list` on `endpointslices.discovery.k8s.io` in the workload namespace.
  The command grants no permissions. Check proxy reachability and access
  separately from application health if the GET fails.
- The child must track the synced Service. Its ready EndpointSlices must
  reference the verified Pods by UID. The verifier checks Service and
  endpoint bindings before and after probing, then rechecks Pods, workload
  and GitOps state. A failed requested check fails the command. The result
  includes `observed.http` on success and omits response bodies.
- This samples a Service through the API server. It does not exercise
  external ingress or every replica, demonstrate Prometheus ingestion,
  or qualify a release for promotion. Use application-owned tests for
  business behavior and the existing promotion workflow for release evidence.

### Concurrent dev releases

Both delivery adapters maintain one dev PR per app and environment on
`delivery/apps/<app>/<environment>`. Newer checked revisions replace the
proposal on the same branch. Git ancestry orders source commits. Workflow
run number and build attempt order retries of a single source SHA. The image
workflow queues pending jobs per concurrency group. Completion order can
differ from commit order.

The writer and PR gate check source history against main, including changes
followed by a revert. A change to the standard release file or the additional
app's files also invalidates an in-flight build. Another app's registration
and policy-only edits can proceed independently. For an invalidated build,
wait for the newer publication or request a fresh run on main. Check the
source and digest in the PR after each update. The standard image receipt
is still required. Additional app commit trailers identify the proposal
and allow a digest-only comparison. They provide no registry attestation.

Enable [strict required checks](../../docs/operations/personal-fork.md#require-the-delivery-check-on-main).
When main advances, use Update branch on the PR and wait for checks again.
A changed app source requires a fresh publication. Keep manual changes on a
separate branch. Unexpected commits or a concurrent push stop the writer.
After a failed PR creation, rerun the job to reuse the pushed proposal.

Before the first run after upgrading, review outstanding dev PRs using the
old branch format. Close obsolete PRs and review any leftover unmerged
legacy app branch before deleting it. A merged bot commit already on main
can be reused directly.

### Recover a failed publication

| Last successful step | Recovery |
| --- | --- |
| Source checks, build or scan failed | Fix the inputs in a source PR. Retry a transient failure in its original run. |
| The image job succeeded and the proposal failed | Resolve the reported error. In the original delivery image run, rerun only `propose-dev` or the additional app's `propose` job. It consumes the producing job's digest and attempt. |
| Someone closed the digest PR by mistake | Reopen the current PR or rerun its proposal job. Review any manual branch edits first. |
| The summary reports a stale build | Use the newer main run. If needed, dispatch delivery checks on main with `publish_image` or `publish_app`. |
| A merged image caused a regression | Preview a dev rollback for that app. |

### Roll back one dev image

On main, select **Actions > delivery rollback > Run workflow**. Enter the
registered app name, leave `target` at `previous` and keep `create_pr` off.
This reads the first-parent history of the app's dev release on main.
The summary shows the current and previous distinct images and a main
commit containing the selected release. For another target, use a main
commit which changed that file. For example, in a fork with echo-api:

```bash
git fetch origin main
git log --first-parent --oneline origin/main -- apps/echo-api/kustomize/workload.yaml apps/echo-api/deploy/workload.yaml
git log --first-parent --oneline origin/main -- apps/demo-api/helm/values/releases/aws-dev.yaml
```

For additional apps, rollback follows exact file moves across directories
or filenames when both revisions register the same app and dev target.
Move the file and update its registration together. A copy, a delete followed
by a later re-add, or a move with content edits starts a new history.
The preview identifies both paths. Only the current manifest receives the
historical digest. Preview again after a move and close stale proposals.
The standard Helm release still uses its configured release path.

Use the release commit from the summary as `target` and enable `create_pr`.
This needs the existing DELIVERY_PR_TOKEN. Creation checks GHCR availability
and renders the proposed change. The standard app requires its original
publication receipt at creation and PR validation. Receipts expire after
30 days. Choose another eligible release or publish a source fix if the
receipt is unavailable. Additional apps use the main manifest history and a
literal digest from the fork's GHCR package.

Review and merge the rollback PR manually, even for an auto-merge app.
The PR gate recomputes the expected single-file change and checks that the
current release is still the one selected. If it moved, preview again.
Use strict required checks. A retry can reuse an existing rollback branch.
Review other open release PRs for this app before merging.

The selected image must work with the current schema and configuration.
Source, database data and resources have independent lifecycles. Check every
consumer of a shared manifest with `python3 scripts/delivery/flow.py bindings`.
Verify the synced revision, running image and health on live clusters.
Returning to a historical dev digest keeps optional runtime verification
while suppressing automatic test proposals. A new source fix follows the
ordinary publication flow.

### Checked plan and operator intent

After applicable jobs pass, the aggregate shows the version 1 plan in its job
summary. For a main push or manual main check it also uploads
`checked-plan.json` in `delivery-plan-<checks-run-id>-<attempt>` for 30 days.
A PR gets the summary. The plan records the application, repository, checked
Git range, producer, selected checks and environments, and publication intent.
Its `head` identifies the checked checkout. Runtime targets describe the push
route before feature switches. Actual deployment, image digest and runtime
verdicts belong to their respective producers.

The image workflow consumes the successful upstream run's named artifact. It
checks the repository, workflow, event, branch, head, run and attempt before
using the plan. A missing or mismatched plan fails the route. Each main checks
run keeps its own concurrency group; superseded PR checks may still cancel.
Publishing jobs for the same source SHA share a group. A failed or manually
cancelled main check can be retried from that checks run.

| Change | Static application render | Push runtime targets before switches | Automatic test PR after dev acceptance |
| --- | --- | --- | --- |
| Local cluster declaration | local | None | No |
| Standard AWS overlay | Corresponding AWS environment | None | No |
| AWS base | All AWS environments | None | No |
| Shared platform or chart template | All environments | None | No |
| One environment's values file | That environment | None | No |
| One environment's release file | That environment | That AWS environment | Only a dev release change |
| App source | All environments | None | No |

Each AWS delivery entry can opt into live acceptance with `runtime_stage`
(`dev`, `test` or `prod`) and a release path. A push selects that entry only
when its release path changes. Dispatch **delivery runtime** with the delivery
environment key to reverify after platform, chart or values changes. The route
rejects an unknown or ineligible manual target before requesting a runner.
The checks plan lists requested push targets before feature switches. The
runtime matrix applies the production switch before it schedules jobs.

Mixed changes take the union of affected targets. Platform static checks still
lint shared charts and render the three standard AWS overlays. Production
runtime always requires its extra switch. An unmapped cluster path gets broad
static coverage without selecting a live target by itself.

For a no-cloud handoff rehearsal, dispatch **delivery checks** on main with
**publish_image** unchecked. The **delivery image** route reads the plan and
shows its producer in the job summary, even with publication disabled. Publish
and propose-dev should skip. A manual check may explicitly request publication
on main; the repository publication switch must also be enabled. A manual
runtime verification defaults to verification only; opt in to a test PR when
selecting dev. The push runtime workflow still classifies its own push range
using the same routing function and can start alongside checks.

Current tooling:

```bash
python3 scripts/checks/repository.py
python3 -m pip install -r scripts/ops/requirements-preflight.txt
python3 -m unittest discover -s tests -v
bash scripts/checks/terraform.sh
python3 scripts/delivery/flow.py render --environment local
python3 scripts/delivery/flow.py platform
```

Helm is required for the local render integration test. Terraform checks cover
five roots with `init -backend=false` and validation, never plan/apply. Platform
checks lint/render repository-owned charts and AWS Kustomize overlays. They do
not download every external controller chart or prove live compatibility.

## Promotion stages

The repository's `config.json` selects one concrete target per promotion stage.
The personal route ships with `"promotion": {"dev": "aws-dev", "test": "aws-test"}`.
Each stage value selects an entry in `environments` whose `runtime_stage` matches the stage.
The image workflow proposes the first release to dev. A verified dev candidate
can advance to test. The PR gate checks the same predecessor and source report.
Every release PR changes only its target release file.

In **delivery promote selected release**, choose `source_stage=dev` to reverify
the configured dev target and propose test. For a test-to-prod proposal, add
`"prod": "aws-prod"` to the promotion map, enable `DELIVERY_PROD_ENABLED`, then
choose `source_stage=test`. Configure each stage in its own target entry with
a distinct release path. A target outside the promotion map can participate
in runtime checks, but a release change there cannot pass the promotion gate.
The runtime workflow still accepts a concrete delivery environment key for
manual re-verification; leaving it empty selects the configured dev target.
Personal inventory aliases and cloud access are configured separately.

To inspect the resolved path offline, run
`python3 scripts/delivery/flow.py promotion-route --source-stage dev`.

## Optional cloud jobs

For a public personal fork, use the [first release instructions](../../docs/operations/personal-fork.md).

| Variable | Meaning |
| --- | --- |
| `DELIVERY_PUBLISH_ENABLED=true` | Require the PR token for an eligible publication. Set false to pause publication |
| `DELIVERY_RUNTIME_ENABLED=true` | Permit read-only acceptance against existing trusted runtime runners/clusters and subsequent promotion PR preparation |
| `DELIVERY_PROD_ENABLED=true` | Permit prod runtime acceptance. Promotion into prod also requires a configured prod destination. |

With no publish override, setting the DELIVERY_PR_TOKEN repository secret enables
publication. Runtime and prod default to disabled. Checks run without variables. The obsolete
`DELIVERY_FLOW_ENABLED` can be removed from repository settings after migration.

Publication uses GHCR and `DELIVERY_PR_TOKEN` for a bot with narrowly scoped
Contents/Pull requests write access. A GitHub App integration must refresh its
installation tokens; a static short-lived installation token is not a durable
secret. Generated PRs use the selected merge policy and repository protection rules.

Runtime jobs use existing labels
`self-hosted, linux, x64, trusted-runtime, aws-dev` or `aws-test` and matching
GitHub Environments `aws-dev-runtime` / `aws-test-runtime`. Supply environment
variables `AWS_RUNTIME_ROLE_ARN`, `AWS_REGION`, `DELIVERY_CLUSTER_NAME`, and
optionally `DELIVERY_APP_URL`. Existing OIDC, EKS Access Entry and namespace
RBAC must be present. Runtime checkout is bound to the caller's current main
SHA. No Terraform administrator identity is used.

The source environment is reverified before proposing the next environment's
same digest. Successful dev verification after a dev release-file change can propose test automatically;
manual promotion can also reverify the current source. The human merges the
PR. Canary pauses require the normal explicit operator action; verifiers do
not bypass pauses. A short-lived CI verification report binds the accepted
release and input hashes; historical evidence bundles are not dependencies.

HTTP `/version` fields and the configured Prometheus query remain **demo
adapters**. Live logs/traces acceptance is unimplemented and not reported as
verified. Private ECR, cross-repository promotion and prod live acceptance are
outside this increment.

## Verification report and promotion

Runtime report schema 1 records the application, environment, expected release
(image repository and digest, source commit and build metadata), GitOps revision,
repository, producer job, run ID and original attempt. Observations include the
Argo Application, synced revision, workload identity, deployed image, Pod image
IDs and source annotation. When a Rollout exposes a current hash, its matching
owned AnalysisRun names, UIDs and phases can be attached (up to eight recent
runs). Analysis references provide diagnostic context; absence alone proves
nothing about an analysis result.

The runtime script records passed, failed or superseded. An observed descendant of the requested revision ends the run with a diagnostic. Reverify current main to produce a new promotion report. Successful verification
uploads `delivery-verified-ENV-RUN-ATTEMPT`; a script failure uploads a separate
`delivery-diagnostic-ENV-RUN-ATTEMPT` when the report was written. Preparation
failures, timeouts imposed by the runner, and cancellations can leave only Actions
logs and step outcomes. Artifacts are retained for 30 days.

The reusable verifier exports the successful producer's artifact name. The caller
uses it even when only the proposal job reruns. The PR gate checks the specific
main workflow attempt, exact successful source job, artifact and source input
hashes. A sibling environment may still be pending or have failed. Existing
deployed release files remain valid. Pending PRs with pre-schema or expired
evidence require fresh source verification.

Test and prod proposal writers share a concurrency group per target. If GitHub replaces a pending
proposal in that group, reverify the desired current candidate to request it again. A matching open proposal
with valid evidence is reused. A stale matching PR is reported for review and
closure before reproposal. A retry can reuse a pushed branch with the exact
prepared tree. Candidate comparison includes the application, destination and
immutable image. Separate newer images can have their own PR. Required checks
and up-to-date branch protection still apply before human merge.

### Effective GitOps inputs and dev admission

The static gate renders the local root Helm chart or the AWS root Kustomize overlay
and locates the configured child Application. It checks the child's repository,
revision, chart, release name, destination and ordered value files. It renders
the child with its own Helm inputs and compares the cloud workload's image and
annotations to its release. AWS renders need both kubectl and Helm.

A release PR changes one target release file. Put deployment settings such as
replica counts and rollout steps in a separate configuration PR. New dev entries
must match the successful main image publish job and its original
`published.json` receipt, including digest, source commit, run ID and attempt.
A newer application source requires a new publication. Existing deployed
releases can be verified and promoted using current source-environment evidence.
Expired dev receipts require a new publication to admit a pending dev candidate.

The source fingerprint covers the selected environment configuration and values,
its cluster paths (including AWS base), the shared chart, platform files and
delivery logic. The source release has a separate file hash. Each environment's
registered values and release files are excluded from other environments' hashes.
After upgrading from the previous fingerprint, reverify the source before promotion.

### Hosted kind runtime rehearsal

Run **delivery kind rehearsal** manually from main. On one hosted runner, A is
the first parent of the dispatch commit and B is the dispatch commit. Both
revisions must support the current demo chart and image contract. Each image is
built from its own clean checkout and loaded into the same run-specific cluster.
The verifier waits for Argo, the stable Rollout and ready Pods, then checks the
local image, HTTP endpoints and metrics. Once B passes, it checks that the live
verifier rejects A's image identity on B, and separately rejects A's replaced
root. Each negative check requires its specific error.

The artifact `delivery-kind-RUN-ATTEMPT` contains `kind-a.json` and `kind-b.json`
after both verification steps execute. Check `stable_rs`, `pod_image_ids`,
`gitops_revision`, `http_version`, `wrong_image` and `replaced_root`. Wait counts
depend on when the verifier first samples the cluster. Cleanup targets only the
run's kind cluster. AWS credentials and publication switches are unnecessary.
Kind observations use local image IDs and are outside the promotion report allowlist.

### Hosted report handoff rehearsal

On main, run **delivery report rehearsal** with **retry_consumer** checked. The
fixture uploads one synthetic artifact. The consumer downloads it, checks the
specific attempt and successful reusable job using the Actions API, then exits
with the requested rehearsal failure on attempt 1. Select **Re-run failed jobs**.
The consumer should pass with producer attempt 1 and consumer attempt 2 in the
summary. Leaving the input unchecked performs a one-pass handoff. The fixture
is outside the live promotion allowlist and contains no runtime acceptance.

## Repository settings handoff

Push this increment on the current feature branch and observe `delivery
quality-gates`. Require the new check on main and remove superseded legacy
required-check contexts as part of the same transition. Do not merge a branch
whose applicable new checks are incomplete, and do not treat an absent old
workflow as a passed new check. Keep strict up-to-date protection for promotion
PRs. YAML changes alone do not update branch protection or rulesets.

Check current CODEOWNERS enforcement in repository settings. This increment
defines directory rules but does not create reviewers or change account roles.
Publication/runtime enablement is a later operational step after its actual
credentials, cluster access and rehearsal are ready.
