# Local lifecycle and GitOps handoff

Use `python3 scripts/ops/cli.py COMMAND --env local`. The previous path
`python3 scripts/ops/local.py COMMAND` delegates to the same kind-only flow.
Install Python 3.10+, PyYAML 6.0.3, Docker, kind, kubectl, Git and Helm.

## Responsibilities and commands

The tool creates kind, installs the pinned Argo CD bootstrap, applies a GitOps
root and checks environment delivery. Argo manages the remaining components
and applications. Workload configuration stays in GitOps, not the CLI inventory.

| Command | Behavior |
| --- | --- |
| `show` | Validate and print selected environment configuration; no tools or writes |
| `doctor` | Check installed tools; no live readiness claim |
| `create` | Create named kind cluster if absent, export connection and wait for nodes |
| `install-argocd` | Install the pinned Argo CD manifest and wait for controllers |
| `deploy` | Resolve a Git ref, render child Applications, apply the root and print the verify command. Argo CD continues syncing after deploy returns |
| `status` | Show nodes and Argo Applications |
| `verify` | Check nodes, Argo and declared Application convergence; no deployment |
| `connect` | Back up/merge selected shared kubeconfig and switch its context explicitly |
| `destroy` | Delete confirmed kind cluster and its dedicated connection file |
| `up` | Source/render preflight, create, install-argocd, deploy, verify |

`--dry-run` validates configuration/arguments and prints phases. It invokes no
tools, writes no files and does not prove network or runtime readiness.
For AWS commands use `scripts/ops/cli.py` with a personal dev or test entry.

## Inspect before changing an existing cluster

For an already running rehearsal, no deletion or recreation is necessary:

```bash
python3 scripts/ops/cli.py show --env local
python3 scripts/ops/cli.py verify --env local --cluster startup-devops-baseline
python3 scripts/ops/cli.py connect --env local --cluster startup-devops-baseline
kubectl get nodes
```

Use the actual cluster name, and the original fork repository through configuration
or `--repo-url` if different. Standalone verify reads the deployed root ref.
It ignores the inventory's revision and leaves the cluster unchanged.
For a pinned root it checks the installed commit. For a tracking root it
resolves the remote ref and waits for the root and same-repository children
to report that exact commit. A healthy but outdated application stays pending.

Use `verify --revision main` to require tracking of that branch. Use
`verify --revision FULL_COMMIT_SHA` to check an exact snapshot, even on a
tracking root. This snapshot check makes no claim about the latest branch tip.
A different pinned SHA or a different named ref fails the check.

Verify fetches the target source separately, preserving the deployed root's Helm
inputs so an existing local-image rehearsal need not be rebuilt or redeployed.
Argo's API can omit empty Helm parameter values and false forceString fields.
The verifier restores only those API defaults for rendering/comparison; explicit
nulls or invalid types fail, and real parameter changes remain mismatches.

## Configure and create

Initialize the personal inventory before the first run:

```bash
python3 scripts/ops/cli.py init-config
```

Edit the local environment's cluster/repository/revision as appropriate, then:

```bash
python3 scripts/ops/cli.py show --env local
python3 scripts/ops/cli.py up --env local --dry-run
python3 scripts/ops/cli.py up --env local
```

## Choose what Argo CD tracks

New inventories select `main`. An explicit `--revision` overrides
`environments.local.gitops.revision` for that command. Push changes first.
The CLI fetches a snapshot for validation. The root and same-repository
children receive the selected ref unchanged. External charts keep their own versions.

| Input | Behavior after deploy |
| --- | --- |
| `main` or `feature/example` | Track the named remote branch |
| `HEAD` | Track the remote default branch, which may differ from your checkout |
| `v1.2.3` | Track that tag, including any later retargeting |
| Full commit SHA | Stay on that commit until the next explicit deployment |

Use distinct names for branches and tags. To pin the current pushed checkout,
run `python3 scripts/ops/cli.py deploy --env local --revision "$(git rev-parse HEAD)"`.

**Upgrade an existing pin in place.** Installing the CLI and running verify
preserve the old pin. The next deploy or up uses the selected ref, including
an existing inventory's `main`. Review the changes before switching. This
root enables automated sync and pruning. Later merges can update or delete
managed applications and platform resources without running the CLI again.
A shared release manifest can also update local when another environment publishes.

```bash
python3 scripts/ops/cli.py preflight --env local --check-inputs --revision main
python3 scripts/ops/cli.py deploy --env local --revision main
python3 scripts/ops/cli.py verify --env local --revision main
kubectl --kubeconfig "$HOME/.kube/startup-devops-baseline/startup-devops-baseline.yaml" \
  --context kind-startup-devops-baseline -n argocd get applications \
  -o custom-columns='NAME:.metadata.name,TARGET:.spec.source.targetRevision,SYNCED:.status.sync.revision,STATUS:.status.sync.status'
```

Preflight reports `requested_revision` and `resolved_revision`. Deploy applies
the root asynchronously. Verify prints `observed_revision` after convergence.
If the ref moves during a check, review the new tip and repeat the check.
Use a SHA for reproducibility. Only deploy and up write the root. Changes to
the root manifest itself or inventory overrides require another deploy.
The adapter supports one Helm app-of-apps root and its direct children.

For a fork, set `gitops.repository` or pass a credential-free `--repo-url`.
Private source access for the operator and Argo must be provisioned separately;
this increment does not configure repository secrets.

Defaults retain kind node v1.30.0, Argo CD v3.5.2 and loopback host ports
8080/8443. This is not a component upgrade. Existing clusters retain their port
mappings; `create` does not recreate them. Lifecycle up/deploy use the images
already declared in GitOps, including the default demo's registry image. They do
not automatically replace it with a local build. Applying a new root to an old
local-image rehearsal can therefore change the selected demo image; start with
verify/connect when you only want to inspect that rehearsal.

## Local monitoring credentials and recovery

Local `deploy` and `up` prepare `observability/observability-grafana-admin`
before applying the root when the rendered monitoring chart requests
that Secret. On a fresh cluster the CLI generates a random Grafana password.
On upgrade it copies the two admin keys from `observability-metrics-grafana`
if present. Future deployments reuse the independent Secret. Argo may prune
the old chart-owned Secret after switching the Grafana Deployment. Deleting
the kind cluster also deletes its credentials.

For an existing cluster, push the change to the repository configured for
local GitOps, then deploy that revision and verify it in place:

```bash
python3 scripts/ops/cli.py deploy --env local --revision main
python3 scripts/ops/cli.py verify --env local
```

For a manual root deployment, provision the independent Opaque Secret with
nonempty `admin-user` and `admin-password` keys before applying the root.
Copy the current keys first when upgrading. Keep credentials out of Git.

Verification lists Applications once per poll. It reports changed blockers,
a heartbeat after 60 seconds without changes, and remaining blockers at
timeout. Use `verify --env local --verbose` to see each poll command.
`lastSyncReason=InsufficientCPU` describes the last failed sync. Check current
Pod scheduling before resizing the VM. For an OutOfSync/Healthy Application,
inspect the reported resource names with `argocd app diff monitoring` in
the matching Argo CD context.

## Connection handoff

Whenever connection export succeeds, the tool atomically saves a dedicated file:

```text
~/.kube/startup-devops-baseline/CLUSTER.yaml
```

This file has mode 0600, remains after success/failure, and is refreshed from kind.
Execution still uses a temporary private copy and explicit `kind-CLUSTER` context.
Create/delete receive an isolated KUBECONFIG as well. Only explicit connect writes
the shared user configuration or switches its context.

For debugging without changing the shared configuration:

```bash
kubectl --kubeconfig ~/.kube/startup-devops-baseline/startup-devops-baseline.yaml --context kind-startup-devops-baseline get nodes
```

`connect` targets the single `KUBECONFIG` file if configured, otherwise
`~/.kube/config`. With multiple KUBECONFIG files, select the write target:

```bash
python3 scripts/ops/cli.py connect --cluster startup-devops-baseline --kubeconfig-file ~/.kube/config
```

An explicit target is not a shell environment change; when KUBECONFIG contains
multiple files, use `kubectl --kubeconfig TARGET ...` if another file's
current-context takes precedence.

Connect preserves other named entries, preferences and extensions, makes a 0600
backup, writes atomically, and selects the target kind context. Identical kind
entries can be adopted. Exports recorded by this tool can be updated after a
cluster rebuild. Unowned conflicting entries or manually changed owned entries
are rejected before changing the target. Resolve the conflict or choose another
cluster name/config file; there is no blanket force-overwrite option. Do not run
concurrent writers against the same shared config. Symlink targets are rejected.

## Verification scope and separate demo checks

With no app selector, verify checks nodes, the pinned install's Argo controller workloads,
root/declared child source and destination, requested commit reconciliation,
Synced/Healthy and active Application errors. A paused or unhealthy application
cannot be accepted merely because its resources exist. The tool does not promote
Rollouts or change applications during verification. Direct child Applications
come from the rendered root, so a new application's name need not be added
to Python. It does not probe Services, HTTP routes, application versions or metrics,
and does not prove business correctness or telemetry ingestion.

For [application checks](runtime-checks.md#verify-applications-from-the-inventory),
select `--app NAME` or `--all-apps` on verify. Add `--http` to include
readiness and the app's declared expectations. These commands use the clean
checkout SHA, so update the checkout after merging a release.

The previous demo-api source-image and runtime path is now an optional example:

```bash
python3 scripts/examples/demo_api.py up --revision YOUR_PUSHED_REF --dry-run
python3 scripts/examples/demo_api.py verify --cluster startup-devops-baseline
```

Example up/build/deploy retain clean-source equality, source-labelled local
images, kind image load and demo-specific overrides. Example verify waits for the
root and child Applications to reconcile, become Synced and Healthy, and finish
their active sync operations. It then waits for the current Rollout generation
and ready Pods in the stable ReplicaSet. After convergence, an image, source
commit, HTTP or metrics check that fails ends verification immediately.
Use lifecycle verify for registry images, whose source commit can differ from
the GitOps revision. See [runtime check boundaries](runtime-checks.md).
Old `local.py build` moves to `scripts/examples/demo_api.py build`; local.py
up, deploy and plain verify retain lifecycle-only semantics. The optional example up is
the deliberate replacement for the old combined demo rehearsal.

## Destroy

```bash
python3 scripts/ops/cli.py destroy --cluster startup-devops-baseline --confirm startup-devops-baseline --dry-run
python3 scripts/ops/cli.py destroy --cluster startup-devops-baseline --confirm startup-devops-baseline
```

This deletes in-cluster data and the dedicated connection file. Docker images,
shared kubeconfig entries/backups and its current-context remain unchanged; switch
away or remove stale shared entries deliberately. No AWS or Terraform command is
invoked. Failures otherwise leave resources and exported connections for debugging;
there is no automatic rollback or full lifecycle retry.
