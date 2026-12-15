# Environment and application verification

Plain `verify` checks local environment and GitOps delivery convergence.
Application behavior and continuous monitoring are separate responsibilities.

| Scope | Owner / entrypoint |
| --- | --- |
| Nodes, Argo controllers, declared Application convergence | `scripts/ops/cli.py verify` |
| One or all bound applications at the checkout SHA | `scripts/ops/cli.py verify --app NAME` or `verify --all-apps` |
| One managed workload, image and optional HTTP readiness and metric sample | [Application verification](../../delivery/standard/README.md#optional-http-and-metric-checks) |
| Demo-api local-source Rollout/Pods, HTTP identity and exposed metric | Optional `scripts/examples/demo_api.py verify` |
| Existing AWS demo release acceptance and promotion | Existing optional `scripts/delivery/runtime.py` workflows |
| Continuous metrics/logs/traces and alerts | Platform observability declarations and their backends |
| Future custom application smoke tests | Application-owned test script or Kubernetes Job |

## Verify applications from the inventory

Use a clean checkout of the GitOps repository for the target cluster. Run
from its root after merging and pulling the release. Keep reports outside
the checkout. Application verification requires Git, Helm and kubectl.

```bash
python3 scripts/ops/cli.py verify --env local --all-apps --http --dry-run
python3 scripts/ops/cli.py verify --env local --app demo-api
python3 scripts/ops/cli.py verify --env local --all-apps --http
```

- Choose the inventory key with `--env`. The CLI uses its delivery environment
  and root profile. The preview shows the selection without rendering,
  contacting the cluster or writing a kubeconfig.
- With kind, the CLI refreshes the dedicated connection and uses an isolated
  kubeconfig for the selected named cluster. It leaves the user's context alone.
- Each app must match the checkout SHA, including its Argo CD sync revisions,
  workload and Pod image digests. Plain local `verify` checks the deployed
  ref against the remote. App mode checks the checkout. To require a specific
  local branch or tag, also pass `--revision NAME`. A full SHA must equal the
  checkout. Existing pins, HEAD and the base branch work without overrides.
- `--all-apps` checks just the applications bound to that profile in a single
  rendered plan. The CLI validates the entire selection before connecting.
  It checks apps sequentially and reports individual failures in
  `applications[]`. The retry window defaults to 120 seconds per app.
  Set a positive `--timeout` to change it. A failed check exits nonzero.
  No app selection can be empty. The JSON report cannot authorize promotion.
- With `--http`, each selected app needs an HTTP readiness probe and a
  matching Service. The CLI derives the path and port from rendered
  resources, checks the Service and its ready endpoints, then calls the
  probe through the Kubernetes Service proxy. No extra fields are needed
  in `delivery.json`. Omit `--http` for apps without a supported route.
- The lifecycle CLI accepts plain text and skips metric collection.
  For a specific JSON field or metric sample, pass `--expect-json` or
  `--metric` with `--http` to
  [runtime_verify.py](../../delivery/standard/README.md#optional-http-and-metric-checks).

### Personal AWS dev and test

```bash
python3 scripts/ops/cli.py verify --env aws-dev --all-apps --dry-run
python3 scripts/ops/cli.py verify --env aws-dev --all-apps
python3 scripts/ops/cli.py verify --env aws-test --app demo-api
```

Install the same Python preflight dependencies used for deployment and
supply the selected personal tfvars. The CLI resolves the physical cluster
and root profile from the inventory and tfvars, including the HTTP dev
profile. A live check verifies the AWS caller, active cluster ARN and
endpoint, and builds a temporary kubeconfig using the AWS CLI. It runs no
Terraform operations and grants no RBAC. Plain environment verify remains
kind-only. The separate AWS promotion workflow retains its own evidence.

## Other checks

A custom application can be declared as another child Application in the root
chart. Lifecycle checks discover its identity from rendering and use Argo status;
they do not require demo-api labels, a Rollout, a particular Service or HTTP path.
CI remains responsible for the repository's configured build/render checks;
adding a new app does not automatically add its business tests to current CI.

Application smoke tests may later run independently, as a Kubernetes Job managed
by the application's delivery configuration, or as an explicit post-deployment CI
step. Lifecycle orchestration can consume their exit/result without absorbing
their probe configuration. No arbitrary executable hook/plugin mechanism or new
continuous runtime detection platform is introduced by this increment.

The optional demo verifier checks exposed metrics through the Service proxy;
it does not prove Prometheus, Loki or Tempo ingestion. Its generation/replica
counters accept nonnegative integers or decimal strings while rejecting nulls,
booleans, negative/fractional or malformed values. It does not auto-promote a
paused Rollout. The previous counter hotfix remains in that example adapter.
