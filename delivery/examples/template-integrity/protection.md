# Template merge protection

## What runs in this checkout

The `delivery template-integrity` job runs even for documentation changes.
The existing `delivery quality-gates` aggregate requires explicit success
and the exact `checked_sha` for this event. A missing, failed, cancelled or
skipped job cannot produce a successful plan through this aggregate.
No repository settings change when this patch lands. No new application
fields, template roots, write tokens or publishing permissions are needed.

| Event | Protected input | Compared commit |
| --- | --- | --- |
| PR to main | Event base matching the fetched main tip | GitHub test merge with the exact base and PR head as ordered parents |
| Main push | Event `before`, an ancestor of the pushed commit | Actual push SHA, including any merge resolution |
| Manual run on main | First parent of the current main tip | Current main SHA |
| Manual run elsewhere | Fetched main | Selected preview SHA, ineligible for main publication |

The job checks the event checkout against Git objects. It loads only the
baseline blobs for `common.py`, `template_inputs.py` and `template_integrity.py`
in a temporary directory with isolated Python and pinned PyYAML. It never
imports candidate code or renders candidate templates. A stale PR, missing
history, unsupported PR target or missing baseline tool fails the job.
Installation assumes the protected branch already contains the offline
checker. For a new repository seed that reviewed baseline before enabling
the job.

The ordinary workflow admits only `empty` and `unchanged`. A valid new
version still returns `review_required` and blocks this workflow, even
after a human approval. An invalid mutation fails the comparison. Existing
app-local Helm and Kustomize paths are unaffected. To publish shared assets,
complete the isolated rehearsal below and review an explicit cutover of
the closed workflow, including the main-push recheck. Never change the
aggregate to ignore a missing result.

## Independent enforcement

A PR can propose edits to its own workflow and aggregate. A GitHub Actions
App ID alone cannot identify the trusted workflow implementation. Keep
the verifier and admission policy in a separately controlled installation.
Require a dedicated GitHub App check named `trusted template admission`
from that App's numeric ID before enabling shared releases. Do not issue
its credentials to repository jobs. The App and hosted rules require
separate deployment. This repository includes the decision function
and a local Git rehearsal, with no registered App or running service.

Use `scripts/checks/template_admission.py` from that reviewed installation.
The controller calls `admit` with these inputs.

- Use a fresh full Git mirror with the target `refs/heads/main`. Bind the
  target repository ID, trusted evidence issuer ID, base, PR head and
  proposed merge commit using authenticated host data. Supply a separate
  mirror per repository. Never read approval facts from PR files or outputs.
- Derive `facts` from the latest completed run of the allowlisted verifier,
  including the expected event, installation, repository, workflow and
  current attempt. Compare the observed `repository_id`, `issuer_id`,
  `run_id` and `attempt` against independent expectations. Bind `merge`
  and `result` to that attempt. Only `success` qualifies. Invalidate
  old results on rerun, new commits, review dismissal or base movement.
- Set `reviewed_merge` only after independent owner review of that exact
  proposal. Require `policy_reviewed_merge` for control changes. Set
  `templates_tested_merge` after template tests for a new version. Separate
  policy changes from releases. Keep integration credentials, reviewer
  eligibility and policy outside the PR. An approval for an earlier merge
  cannot be reused.
- The default role is `closed`. Only the designated publisher uses `publish`.
  For `import`, fetch a verified publisher commit from the independently
  configured source, then supply its full SHA as `authority`. Pass any
  independently retained historical SHAs as `retained`. Never accept a
  publisher URL, role or approval from the proposal.
- Any exception, missing evidence or unexpected result blocks admission.
  Emit explicit failure for failed, cancelled or skipped validation. Recheck
  the base, head, review and result immediately before an atomic update.
  On GitHub require strict up-to-date checks and verify the actual push
  separately. A GitHub-generated final merge commit can have a different
  SHA from the test merge. Compare the approved tree with the final tree
  before exporting it. Stop downstream publication on a mismatch.

## Rehearse before activation

Run the tests from the repository root. They use disposable Git repositories,
a receive hook outside the candidate checkout and simulated host facts.

```bash
python3 -m unittest tests.checks.test_ci tests.checks.test_template_workflow \
  tests.checks.test_template_admission tests.checks.test_template_protection -v
```

1. In a dedicated sandbox, install the trusted verifier, two independent
   writers with eligible code owners and the dedicated check provider.
   Confirm ownership for templates, components, records, workflows,
   verifier, tests and CODEOWNERS itself. A single maintainer cannot
   independently approve their own PR. Keep personal defaults intact.
2. Generate the disabled proposal below. Review its exact branch scope,
   merge-only policy, owner review, last-push approval, stale dismissal,
   strict checks, issuer IDs and empty bypass list. Do not replace existing
   protections. Activate only on the approved sandbox target and inspect
   the detailed ruleset export with admin visibility.
3. Prove one clean merge. Attempt failure, cancellation, skipped and missing
   jobs, a same-name check from the wrong source, edited checker or owners,
   a stale review after a new push, a moved base, a direct push and an
   administrator bypass. Record actual refusal, PR and check links and the
   unchanged branch tip for each negative case.
4. In the controlled publication lane, race two different contents for one
   new ID. Require the second proposal to compare again. Verify a matching
   first import succeeds and a mismatched or unverified import fails.
   Recheck the final tree and verify that the personal examples still render.
5. Preserve the original rules and restore the sandbox after the exercise.
   Obtain separate human review for any live rule or workflow cutover.
   On failure keep publication closed, preserve existing required checks
   and revert the policy change through a reviewed PR.

```bash
python3 scripts/checks/template_protection.py --app-id "$ADMISSION_APP_ID" > proposed.json
python3 scripts/checks/template_protection.py --app-id "$ADMISSION_APP_ID" --audit exported.json
```

The generator writes JSON to stdout and never calls GitHub. The audit
expects one detailed, active repository ruleset for `refs/heads/main`.
Use `--branch` for a literal sandbox branch in both commands and adapt the
isolated workflow's target consistently. The audit detects profile drift.
It cannot verify installation ownership, live check provenance, reviewer
eligibility or actual enforcement. Retain hosted test evidence separately.

GitHub references include [PR merge events](https://docs.github.com/en/actions/reference/workflows-and-actions/events-that-trigger-workflows#pull_request),
[required checks](https://docs.github.com/en/pull-requests/how-tos/merge-and-close-pull-requests/troubleshooting-required-status-checks),
[available rules](https://docs.github.com/en/repositories/configuring-branches-and-merges-in-your-repository/managing-rulesets/available-rules-for-rulesets)
and [secure workflow use](https://docs.github.com/en/actions/reference/security/secure-use).
