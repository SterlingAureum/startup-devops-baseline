# Lifecycle CLI logging design

Operators use the lifecycle CLI from a workstation or a CI job. They need to
see which environment they selected, which command ran, what changed, and
where they can inspect the result. The terminal is the default destination.

The first implementation covers personal AWS dev/test, including state
bootstrap, teardown and the standalone AWS deployment entry point. This
document also specifies target behavior for kind and a possible CI file sink.
The examples below illustrate the intended meaning of messages. Exact wording
can vary by release.

## Execution boundaries

The following files live under `scripts/ops/`.

| Entry point | Logging responsibility |
| --- | --- |
| `cli.py` | Identify the selected operation, inventory and environment. Report the outcome, elapsed time and any actionable next command. Preserve machine-readable stdout. |
| `aws_preflight.py`, `aws_state.py` | Identify example or private inputs, resolved paths and the backend. Distinguish configured values from facts verified after initialization. Name the file and field when a check fails. |
| `aws_provision.py`, `aws_deploy.py` | Trace Terraform and AWS/Kubernetes subprocesses at their call sites. Use stage messages for Python steps such as `apply_outputs`. |
| `deploy_aws_stack.py` | Share the cluster deployment stages with the CLI. Report that Terraform outputs came from stdin and whether validation succeeded. Keep their contents private. |
| `aws_state_bootstrap.py` | Preserve native Terraform interaction. Report the foundation state path, destination backend file and export result, including reuse or a conflict. |
| `aws_destroy.py`, `aws_retention.py` | Identify resources proposed for deletion, deletion requests, confirmed absence, retained resources and observations still pending. |
| `local.py`, `connections.py` | Apply the same conventions to kind operations and connection changes. Report dedicated kubeconfig and backup paths after successful writes. |

Log an external script invocation only when a subprocess actually starts or
attempts to start it. When Argo CD reconciles a resource, report the observed
Application status and revision. Direct Terraform users continue to see the
native Terraform interface.

## Terminal output

| Step | Default | Additional detail with `--verbose` |
| --- | --- | --- |
| Target and inputs | Operation, environment, cluster, region, inventory, tfvars and backend location. Label the expected account and report the verified account after checking credentials. | Target resolution and read-only validation calls with timings. |
| Terraform | Actual init, plan and apply commands with safe arguments. Keep the native plan and apply progress visible. Report whether the request was a preview. | Safe descriptions of show, state pull and output calls. |
| Resource changes | Tool, action, context and target. Report important files created, updated, reused, retained or removed. | Resource lookups and verification calls. |
| Waiting | Object, condition and state changes. For a long unchanged wait, emit a heartbeat about once per minute with elapsed time and the last observation when available. | Individual probes and reasons for retries. Preserve polling intervals and timeouts. |
| Completion | Total duration, last confirmed stage, persistent paths and an actionable next step when one exists. On failure, identify the failed or interrupted stage and any uncertain outcome. | Child exit status and an approved diagnostic summary. |

Use `[run]` for an attempted invocation, `[ok]` for a successful command or
stage, `[wait]` for a pending condition, `[error]` for a failure, `[file]` for a
file lifecycle event, `[result]` for the overall outcome and `[next]` for a
suggested operator command. A launch failure has no child exit code. Include
the environment and operation in the trace and use a monotonic clock for
durations.

Build command records from the argv passed to the subprocess. Redact values
before shell quoting. Include the effective working directory when relevant.
A next command should preserve the interpreter, entry point, inventory, selected
environment and required arguments. Quote paths containing spaces. Use prose
when a secret must be supplied. Copyable commands must work after cleanup.

## Preview and partial failure

Example ending for a successful AWS up preview:

```text
[ok] aws-dev/up Terraform plan passed CLI checks (18s)
[file] Temporary working directory removed
[result] Preview complete. Apply and cluster deployment were not run.
[next] .venv/bin/python3 scripts/ops/cli.py up --env aws-dev --confirm startup-devops-baseline-dev
```

Display the working directory after creating it and the plan path after the plan
has been written. Report cleanup after it finishes. If cleanup fails, give the
remaining path and preserve the original deployment error. A process killed
before cleanup may have no final message. A confirmed up run generates and
checks a fresh plan. The CLI keeps no extra plan backup by default.

Example ending when Terraform succeeds and GitOps deployment later fails:

```text
[ok] aws-dev/up Terraform apply completed
[error] aws-dev/up Timed out waiting for the Application to sync. Last state: OutOfSync
[result] Infrastructure applied. GitOps convergence remains unverified.
```

When possible, give a read-only inspection command for the actual kubeconfig,
namespace and Application. An operator can retry the deployment stage after
diagnosis. If apply itself was interrupted, report possible partial changes
and recommend inspecting a fresh plan against the selected state. Report a
rollback only after verifying one.

## Operation-specific rules

- **Preflight and dry-run.** Identify whether preflight inspected examples or
  personal inputs. Dry-run lists intended stages without emitting execution
  records. A real preview may read AWS, initialize a backend and write local
  files. Report specifically whether apply ran.
- **Local and S3 state.** Distinguish a kind cluster from an AWS environment
  using local state. Show the resolved local state path or the S3 backend file
  and known bucket/key. Label a configured KMS identifier as configured.
  Actual encryption and ownership require separate verification.
- **State bootstrap.** Distinguish creation, a no-change apply, export only,
  reuse of an identical file and preservation of a conflicting file. If apply
  succeeds but export fails, report both results. A retry can export from the
  original foundation state.
- **Destroy.** Distinguish a proposed deletion from a completed deletion. Report
  EKS and VPC absence only when verified. Identify the shared state backend
  outside the environment plan. List retained backups and snapshots separately.
  Preserve AWS statuses such as scheduled deletion. An environment teardown
  does not establish account-wide absence. The teardown receipt remains the
  recovery record.
- **Retries and interruption.** Deduplicate unchanged wait messages. If a write
  loses its response, report an unknown outcome. Logging must not retry writes
  on its own. Preserve existing Ctrl+C handling and report the last stage whose
  outcome is known.

## Output channels and optional retention

Send CLI diagnostics to stderr. Preserve parseable stdout for JSON-producing
commands such as show, preflight and dry-run. Preserve native stdin and terminal
behavior for interactive Terraform apply. Logging must not buffer an entire
plan or alter confirmation, exit codes, credential selection or resource scope.

A future explicit `--log-file PATH` option can support CI archives using JSON
Lines. This option is outside the first AWS increment. Use the same sanitized
events as the terminal. Give each run its own file with private permissions
(suggested mode 0600). Preserve existing files. Report file creation failure
before mutations when the operator explicitly requested a log file. If a write
fails during execution, report the incomplete log and the actual operation
outcome. The project or CI system selects the retention period.

Suggested event fields are UTC time, run ID, environment, operation, phase,
event and outcome. Include the cluster, sanitized argv, working directory,
duration, exit status and file state where applicable. A single invocation
uses one run ID. Target fields can be absent before validation.

```json
{"timestamp":"2026-11-30T01:00:18Z","run_id":"example-01","environment":"aws-dev","operation":"up","phase":"plan","event":"command_finished","tool":"terraform","exit_code":0,"duration_ms":18230}
```

## Redaction

- Show known-safe options, resource identifiers and paths. Redact credentials
  in URLs, signed query strings, inline variable values, patch bodies, JSON
  payloads and tokens. Handle separate arguments and option=value forms. For
  unrecognized payloads, show the tool, operation and safe target.
- Honor private calls in every display mode. Do not echo subprocess
  environments, stdin, Secret values, manifests supplied as payloads,
  kubeconfig contents, state snapshots, Terraform output JSON or plan JSON.
  A private file can be identified by its path.
- Sanitize failures at the execution boundary. Exceptions, raw stderr,
  tracebacks and command representations can contain sensitive arguments.
  Preserve safe diagnostic categories, the tool name, exit status and the
  location the operator can inspect.
- Native Terraform and provider output has its own disclosure semantics.
  Mark sensitive IaC variables and outputs appropriately. Keep TF_LOG, shell
  xtrace and full terminal capture opt-in.

## Rollout and acceptance

Keep command rendering in the execution path. Callers supply stage and privacy
information. Reuse the same trace for AWS provisioning, standalone deployment
and teardown. Extend it to kind and connect without duplicate command echoes.
Add a file sink when CI consumers need one.

| Case | Acceptance check |
| --- | --- |
| Preview and confirmed up | Preview contains a plan and no apply or cluster writes. A confirmed run applies its newly checked plan. Next commands contain no removed plan paths. |
| Preflight or launch failure | Identify the relevant input or missing executable. Preserve exit behavior and avoid reporting an unexecuted change as successful. |
| Apply failure, GitOps timeout or interruption | Preserve the primary failure, completed stages, cleanup result and uncertain outcomes. Do not infer rollback. |
| Multiple environments and entry points | Report the selected cluster and backend for dev and test. Distinguish a Python stage from a launched script. |
| Bootstrap and destroy | Exercise SSE-S3, existing and managed KMS keys, and export conflicts. Distinguish retained, confirmed absent and unverified resources. |
| Sensitive input | Inject test markers in argv, stdin, private stderr, URLs and exceptions. They must stay out of terminal traces and future file events. Private outputs still reach their intended caller. |
| Machine consumers and retry | Parse existing JSON stdout. Verify heartbeat behavior, shell quoting and unchanged command counts and arguments across verbosity levels. |

For the first AWS rehearsal, review a local-state up preview, confirmed up and
environment destroy. Repeat those checks for a new S3 backend and a reused S3
backend before deciding whether centralized collection is useful.
