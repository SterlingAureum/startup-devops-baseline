# Add and release your app

This walkthrough uses a personal fork, GHCR and the existing aws-dev cluster.
The app name comes from its directory. The commands assume echo-api, which
serves HTTP on container port 8080. Run them from the fork root.

## Which file changes on release or rollback?

| Registration | Render input | Release target |
| --- | --- | --- |
| Standard app in `delivery/standard/config.json` | Helm chart in `application.chart` | `environments.aws-dev.release` stores the digest, version and publication metadata. |
| Additional app with `publish` | Kustomize directory in `deployments.aws-dev` | `publish.manifest` defaults to `workload.yaml` inside that directory. The publisher edits the literal image on the matching Deployment and container. |
| Deployment-only app | Registered Kustomize directory | Update the pinned image in a GitOps PR. Restore a previous digest in another PR to roll back. |

Use `helm/` for charts and `kustomize/` for Kustomize inputs in new apps.
Existing `deploy/` and custom directories still work. The delivery configuration
selects the directory. The additional app publisher requires Kustomize.
Each consumer profile in the bindings table reads the same directory at its
configured revision. Use separate paths for independently versioned deployments.
The checked plan lists the jobs for this change. Its JSON `application_id`
identifies the standard app. Check `additional_tasks` for your app and
`publish_apps` for additional images requested on main.

## Register checks

### Use an image built elsewhere

Keep the source, tests, image build and scan in the application repository.
In the GitOps repository, put the Kustomize files in `apps/echo-api/kustomize/`
and pin the image by SHA-256 digest. Give the cluster pull access.
The complete minimal descriptor in `apps/echo-api/delivery.json` is

```json
{
  "deployments": {"aws-dev": "kustomize"}
}
```

Omit both `source_check` and `publish`. An empty or null command is invalid.
Keep any existing `namespace` and `required_profiles` when moving a build out.
For a local-only app, use `local` as the key. Multiple profiles can consume
the same directory.

```bash
python3 scripts/delivery/flow.py check-additional-app --app echo-api --environment aws-dev
```

Use the registered key for this check. Attach the child Application to
the desired root using the root's repository and revision. Continue with
[binding checks](#check-where-the-application-will-run). The delivery workflow
validates manifests and bindings and skips source, build, image scan and
publication jobs for this app. Use GitOps PRs for digest changes and rollback.

### Build the image in this repository

1. Put the source and Dockerfile under `apps/echo-api/`. Put the self-contained
   Kustomize deployment under `apps/echo-api/kustomize/`. Include a Deployment
   and a container named echo-api. Use a pinned image in the initial manifest.
   If this is a new app with no image yet, use the standard demo's current
   pinned image to seed the manifest in Git. Keep this new Application out of
   the active GitOps root until its first digest PR merges. The publisher will
   replace the seed with your own GHCR image. To print the seed reference, run
   this in your project's Python environment with PyYAML installed:

   ```bash
   python3 - <<'PYTHON'
   import json
   from pathlib import Path
   import yaml
   cfg = json.loads(Path("delivery/standard/config.json").read_text())
   dev = cfg["environments"][cfg["promotion"]["dev"]]
   image = yaml.safe_load(Path(dev["release"]).read_text())["image"]
   print(f"{image['repository']}@{image['digest']}")
   PYTHON
   ```

   For an app already running, keep its current image digest.
2. Copy the descriptor:

   ```bash
   cp delivery/examples/delivery.json.example apps/echo-api/delivery.json
   ```

   The example runs `docker build .` from the app directory. Business tests are
   optional. To run tests and a build, choose
   `"source_check": ["bash", "ci/check.sh"]`. For example, a Python app with
   unittest cases under `tests/` can use:

   ```bash
   # apps/echo-api/ci/check.sh
   set -eu
   python3 -m unittest discover -s tests -p 'test_*.py' -v
   docker build .
   ```

   To try the supplied echo-api health test, copy it once:

   ```bash
   mkdir -p apps/echo-api/tests
   cp delivery/examples/test_echo_health.py.example apps/echo-api/tests/test_health.py
   (cd apps/echo-api && python3 -m unittest discover -s tests -v)
   ```

   Changing the health response from `{"status": "ok"}` to another value should
   fail this check. Restore the response before merging the source PR.

   Keep one descriptor per app. Existing central `additional_apps` entries
   continue to work. Move the entry into the app file and remove its central
   entry in the same PR when migrating. A duplicate names both files in CI.

3. Set your Argo CD Application's source to the fork, main, and
   `apps/echo-api/kustomize`. Include the Application in your active environment
   root when ready to deploy. For a seeded app, do this after the first digest PR merges. The Application selects the deployment
   destination. The descriptor tells CI what to check and publish.

## Check where the application will run

From the repository root, use Python with PyYAML, Helm and kubectl. This
reads the checked-out tree and renders the GitOps roots offline.

```bash
python3 scripts/delivery/flow.py bindings
```

- `standard` lists the standard release file and profiles for each target.
- `registrations` shows each additional deployment directory, its publish
  manifest and all consuming profiles. An empty `consumers` list is valid
  while preparing the first image or running checks only.
- `bindings` shows each rendered child, destination, source revision and
  rendered images. The local CLI preserves the selected Git ref on the root and its children.
  A local and an AWS child can share one folder. A change reaches each
  cluster when it reconciles a revision containing that change.
- On pull requests CI compares the proposed tree with the base. Review
  `path_changes` for an existing child pointing to a different directory and
  `removed` for detached children. Check for pruning in both cases.
  To compare locally, add `--base-dir /path/to/base-checkout`.

Use a plain single-source Kustomize Application in the root's repository
and revision. Match the app directory name or append the delivery target,
for example `echo-api-aws-dev`. Custom child names are discovered by source
path. When a target has its own registered folder the child must use it.
A target without a folder can consume an existing registered folder.
In each root only one child can bind the app. The destination defaults
to the standard app namespace. Set `namespace` in the descriptor if needed.

After attachment, optionally add `required_profiles` to `delivery.json`
to require the app in specific profiles. Use exact root source paths
from the report. The source-build example below requires
only the personal HTTP profile. For a deployment-only app, add just
`required_profiles` to its existing descriptor.

```json
{
  "source_check": ["docker", "build", "."],
  "deployments": {"aws-dev": "kustomize"},
  "publish": {"environment": "aws-dev", "merge_policy": "manual"},
  "required_profiles": ["clusters/aws/profiles/dev-alb-http"]
}
```

Remove a required path deliberately when retiring the binding. A missing
required child, an unknown required profile or an invalid binding fails
the existing quality gate. AWS preflight shows `additional_bindings`
for its selected profile. Local preflight with `--check-inputs` verifies
the fetched revision.

## Preview registration and binding changes

Run this from the proposed checkout with a separate trusted base checkout.
For a PR, compare the base with the proposed merge result. Both checkouts
must include the GitOps roots, application folders and delivery catalog.

```bash
python3 scripts/delivery/flow.py impact --base-dir /path/to/base-checkout
```

The command renders both sets of roots offline with Helm and kubectl. The
JSON lists changed additional app registrations and compares child
Applications for both the standard app and additional apps. Rows pair by
environment, root source path and app ID. A profile is a possible deployment
target. The command cannot tell which profiles are running.

- `unregistered_still_bound` means the root still declares a child after
  its registration disappeared. Restore the descriptor or review ownership.
- `detached` retains the previous required flag, finalizers and prune
  settings. `last_binding_removed` means no other declaration was found
  across the catalog. Check retention and live resources before retirement.
- `path_changed`, `application_changed` and `project_changed` distinguish
  directory moves, child renames and Argo CD project changes.
- `status: unknown` returns exit code 1. Inspect `issues` and its `side`.
  Result lists may be partial or `null`. If only the base is broken, compare
  the repair with a known good snapshot and verify the live state.

Exit code 0 means the binding comparison completed. Review the changes
even on success. Workload resources, image changes and live health are
outside this preview. Keep using `bindings` and `runtime-plan` for their
existing checks. The preview writes no Actions outputs and schedules no jobs.

## Preview rendered resource changes

Add `--resources` to render each supported child from both trees with the
same local tools. For example, from a feature branch with an up-to-date
`origin/main`, create a separate base worktree outside the repository.

```bash
git worktree add --detach ../delivery-impact-base origin/main
python3 scripts/delivery/flow.py impact --resources --base-dir ../delivery-impact-base
git worktree remove ../delivery-impact-base
```

Review the JSON in this order.

1. Check `status` and `issues`. A failed render, unsupported scope or duplicate
   owner makes the total unknown (`null`, exit 1). For a broken base, verify
   the repair against a known good snapshot. Partial results can still
   identify changes elsewhere.
2. Inspect `resources.targets`. Each row represents an app, environment
   and root profile with a binding change, resource change or unresolved
   comparison. `changed_targets` counts only rendered object changes.
   A child rename can require handoff even with zero changed objects.
3. Match objects by API group, kind, effective namespace and name. A
   namespace move appears as removal and addition. API version changes
   stay on the same object. Review the old cleanup settings before
   assuming a removed declaration will delete a live resource.
4. Compare `recommended` with `planned`. An additional app check can
   validate a shared directory without scheduling runtime acceptance for
   either consumer. `runtime_selected` refers to the standard push route.
   Repository settings and environment policy still apply.

The PR unit job shows an advisory summary using the route job's actual
selection. The preview step does not change required checks. In a local
Git checkout the CLI estimates the same selection against a clean base,
including current worktree changes. If the base is an archive or the
commit is unavailable, `planned` and `runtime_selected` are `null`.

The comparison covers the baseline's Helm and plain Kustomize sources,
including local shared bases. It reports object identities and structural
field paths without raw values, patches or renderer diagnostics.
Use pinned local inputs. External bases, plugins, missing chart dependencies
and unknown resource kinds need separate review. The preview cannot
verify live drift, admission changes or immutable template versions.

## Inspect the expected runtime image

After attaching the app, list its consumers or select a specific profile:

```bash
python3 scripts/delivery/flow.py runtime-plan --app echo-api
python3 scripts/delivery/flow.py runtime-plan --app echo-api --environment aws-dev \
  --profile clusters/aws/profiles/dev-alb-http
```

If local and HTTP dev share the dev manifest, expect two rows in the first
command. With dev publication enabled, both have `publish_target: aws-dev`.
Deployment-only apps have null `publish_target`, `release_file` and
`source_commit`. The rendered image digest remains available.
Compare the Application names,
source paths and image digests. An app that has only been registered has no
runtime target until a root includes its child. See the
[offline runtime plan](../standard/README.md#inspect-expected-workloads-offline)
for the supported workloads and revision fields.

After deployment, use a clean GitOps checkout at the deployed revision.
The [inventory CLI](../../docs/operations/runtime-checks.md#verify-applications-from-the-inventory)
uses the consuming environment, even when local shares the AWS dev manifest.

```bash
python3 scripts/ops/cli.py verify --env local --app echo-api --http
```

The CLI discovers the HTTP readiness path and Service from the rendered
resources. No extra settings are needed in `delivery.json`. Omit `--http`
for workload and image checks alone. Use `--all-apps` in place of
`--app echo-api` to check all apps bound to the selected profile.

If your echo service exposes a JSON readiness response with `status=ok`
and a Prometheus counter, try the [optional HTTP checks](../standard/README.md#optional-http-and-metric-checks).
Use the actual field value and metric name for your application.

```bash
python3 scripts/delivery/runtime_verify.py --app echo-api --environment local \
  --kubeconfig "$HOME/.kube/startup-devops-baseline/startup-devops-baseline.yaml" \
  --context kind-startup-devops-baseline --timeout 120 \
  --http --expect-json status=ok --metric echo_api_http_requests_total
```

## Rename an existing deployment directory

For example, run `git mv apps/echo-api/deploy apps/echo-api/kustomize`.
In the same PR, update `deployments.aws-dev` and every consuming Application's
`spec.source.path`, including the local template when it shares the directory.
Keep the release manifest byte-for-byte identical. Make image and workload
changes in a later PR. For a file rename, also update `publish.manifest` and
the Kustomization resources. Compare the rendered output before and after the
move. Check the bindings and preview a rollback after merging.

## Publish to dev

Keep the example's `publish` block for image publication, or omit it for
checks only. `publish.environment` selects a deployment directory registered
for the catalog's dev target. Its default source manifest is `workload.yaml`.
Set `publish.manifest` to another relative YAML filename if needed. The
selected manifest must directly declare the app's Deployment and container
and a literal pinned image value. Other containers, YAML comments and Service
documents are preserved. Use a dedicated deployment directory per published
environment. Give the cluster read access to the package (public GHCR
visibility is the simplest personal setup).

Configure the fork's repository secret `DELIVERY_PR_TOKEN` with repository
Contents and Pull requests write access, as for the standard demo. With no
publish override the token enables eligible publications. Set the repository
variable `DELIVERY_PUBLISH_ENABLED=false` to pause them. The shared workflow
builds linux/amd64 on a hosted runner, scans the built image, pushes it to
`ghcr.io/<owner>/<repo>/echo-api` and uses its pushed digest. Actions needs
package write access. AWS credentials are unnecessary.

On a source PR the checks build and scan the final linux/amd64 image for each
changed app with a source check and a Dockerfile or publish policy. The default
`docker build .` source check supplies the image directly. Custom source
checks run before the image build. A fixable HIGH or CRITICAL finding fails
`delivery quality-gates`. Require this check in the fork's main branch rules
to block the merge. A deployment-only digest update runs manifest checks.
Publication scans the image again immediately before pushing it.

### What triggers a release

The router compares the checked revision with the PR base or the previous
main revision. It combines decisions per app across the entire Git range.

| Change | Checks for that app | Request a dev digest PR on main |
| --- | --- | --- |
| Source, Dockerfile or other build inputs | Source check and applicable PR image scan | Yes, with publish enabled |
| Deployment-only registration or shared base change outside its registered folders | All deployments for that app and bindings | No |
| First registration with a source check or adding the publish block | Source, applicable PR image scan, manifests and bindings | Yes, with publish enabled |
| Merge policy, namespace, required profiles, deployment path or manifest name | Manifests and bindings | No |
| Only the source_check command in delivery.json | New source check, manifests and bindings | No |
| Deployment files, including a digest update | Affected manifests and bindings | No |
| Moving an existing entry between the catalog and delivery.json | Manifests and bindings | No |
| Removing the publish block | Manifests and bindings | No |

For apps with a source check, files under the app directory outside its
registered deployment folders and delivery.json count as source, including
test scripts. A source check
can run its own build. Removing and later re-enabling publication requests
a fresh release. A policy edit affects future proposals. Review any open
digest PR separately.

The route job prints the selected checks in `additional_tasks` and the
release candidates in `publish_apps`. The quality gate records publication
intent only on main. Shared checks can validate many apps without publishing
them. To request a fresh digest after a configuration change, select the
app on a manual main run:

```bash
gh workflow run delivery-validate.yaml --repo OWNER/FORK --ref main -f publish_app=echo-api
```

The separate boolean `publish_image` requests the standard demo. Leave it
unset to publish only the named additional app. Each checked app gets its
own digest PR on `delivery/apps/<app>/<environment>`. The next build updates
the open proposal for that target. Review this bot-managed branch via the PR.
Once using the shared workflow, the rehearsal-only echo image workflow can
be retired in the fork.

## Choose how the digest PR merges

- `manual` (default): inspect the image, source revision and checks in the PR,
  then merge. Argo CD syncs the updated digest.
- `auto`: enable **Allow auto-merge** in the repository and require
  **delivery quality-gates** on main with **Require branches to be up to date
  before merging**. Use the [personal main ruleset](personal-main-ruleset.json).
  The workflow falls back to manual review if it cannot verify strict checks.
  The workflow requests native auto-merge for the generated PR at its expected
  head SHA. Required reviews still apply. If the settings cannot be verified
  or GitHub refuses the request, the run summary links the PR for manual review.
  This policy applies to generated dev digest PRs. Your source PR follows the
  repository's ordinary merge policy.

For a failed release or an earlier dev image, see
[publication recovery and dev rollback](../standard/README.md#recover-a-failed-publication).

## Rehearse concurrent releases

1. Choose manual merge and merge a source change (v3). Leave its digest PR open.
2. Merge a second source change (v4). Check that the same PR now points to
   v4 and the gate runs again. Rerun the older publication. Its summary
   should report a skipped stale build, with the v4 PR head intact.
3. Change two registered apps together. Expect separate digest PRs. Merge
   one, update the other branch against main, and check its gate again.
4. Merge the current digest and check the deployed image. For a stale build
   without a successor, request a manual publication from current main.

## Rehearse both policies

With manual selected, change the app response and merge the source PR.
Look for the GHCR digest and generated PR in the delivery image run summary
of the respective jobs. Verify the deployed digest still points to the old
release before merging the digest PR. After merge, wait for Argo CD to sync,
compare the Deployment image with the summary, and verify the response:

```bash
kubectl -n startup-apps get deploy echo-api -o jsonpath='{.spec.template.spec.containers[?(@.name=="echo-api")].image}{"\n"}'
kubectl -n startup-apps rollout status deployment/echo-api --timeout=5m
kubectl -n startup-apps port-forward svc/echo-api 18080:80
# In another terminal:
curl -fsS http://127.0.0.1:18080/
```

Repeat with auto selected and a new app revision. Confirm that GitHub waits
for required checks and Argo CD consumes the new digest. For a negative PR
test, lower the startup-apps memory request below the LimitRange minimum in
a separate unmerged PR. The required check should fail and block merging.
