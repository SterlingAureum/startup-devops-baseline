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

## Select a governance profile

Choose a profile per repository in the administrative configuration.
The protected branch and its approval policy apply independently of the
deployment target, repository layout and CI provider. Never let a PR select
its own review level. Keep deployment confirmations and recovery permissions
separate from pull request approvals.

| Profile | Required approvals | Owner and latest-push review | Intended use |
| --- | --- | --- | --- |
| Solo | 0 | Off | One trusted maintainer with a PR record and mandatory checks |
| Team (default) | 1 | On | An eligible owner can review another author's final change |
| Enterprise | 2 | On | Two distinct reviewers are available, including a code owner |

Every proposal requires a PR, a current branch, resolved conversations,
merge commits, both Actions checks and an empty bypass list. All prohibit
deletion and force pushes. Team and Enterprise dismiss stale approvals.
Enterprise is a review policy. Two approvals alone do not establish separate
organizational roles, independent auditing or environment access controls.
The external admission check is optional for every profile.

Solo assumes a trusted writer. Check the workflow changes yourself before
merging. An administrator can edit repository settings and a modified workflow
can change what its jobs check. Use the normal protected merge path and verify
the actual push. Shared template publication in this repository still requires
an independent review path. Keep it closed on Solo. The existing personal
quick-start example retains its own ruleset.

Generate a disabled Solo proposal, then audit a separate, detailed export
after activation. The optional repository argument checks the exact source
and requires a detailed GitHub API response containing the source fields.

```bash
python3 scripts/checks/template_protection.py --profile solo > solo.json
python3 scripts/checks/template_protection.py --profile solo --audit active.json --repository example/lab
python3 scripts/checks/template_protection.py --profile enterprise > enterprise.json
```

### Upgrade without interrupting checks

1. Export the active rule and audit it using the current profile. Inspect
   all overlapping rules, bypass lists, collaborators and required jobs.
   Verify that a real Actions run reported both names on the target repository.
2. Before requiring review, arrange an eligible reviewer for each author
   and path. For Enterprise, verify that two reviewers can actually approve.
   Review the CODEOWNERS change separately and land it on the protected base.
   Keep publication closed during the transition.
3. Generate the target proposal with the same branch and any existing
   independent App ID. Compare the review fields and leave unrelated controls
   in place. Edit the existing rule without disabling protection. Preserve
   the two check sources and strict updates. Never replace the rule with
   the disabled proposal.
4. Fetch fresh details from the same repository and audit the target profile.
   Verify that a current, conflict-free PR with passing checks waits for the
   required approvals. Check that a new commit dismisses the prior approval.
   After eligible owners approve, verify the final pushed tree and jobs.

Separate repositories can demonstrate each policy. Record a live upgrade
only after exercising the transition on the same target. The offline audit
inspects a single rule. Its result cannot establish effective permissions,
reviewer availability or host behavior.

## Team protection for a shared repository

Use GitHub Actions and independent code-owner review. No custom GitHub
App, service or extra secret is needed for this profile. Keep the existing
personal ruleset for a single-maintainer demo. A single author cannot
supply their own independent approval.

| Required check | Expected source | Evidence to inspect |
| --- | --- | --- |
| `delivery quality-gates` | GitHub Actions (15368) | Explicit success for every applicable job and the exact comparison SHA |
| `delivery template-integrity` | GitHub Actions (15368) | Baseline, event SHA and comparison of immutable versions |

A source binding identifies GitHub Actions. It cannot distinguish one
Actions workflow from another. A PR can edit its own workflow or aggregate.
Owners must review changes to workflows, CODEOWNERS, rules, verifier code,
tests and release policy. Keep those edits separate from publication.
Inspect the run for the current merge and the final pushed tree. Recompute
after a base change, a new push, a rerun or a dismissed review.

Generate a disabled proposal and audit a separate export of the active rule.

```bash
python3 scripts/checks/template_protection.py > proposed.json
python3 scripts/checks/template_protection.py --audit exported.json
```

Both commands run offline. Use the detailed repository ruleset export
with administrator visibility. Check the exact branch scope, merge-only
policy, owner and last-push approval, stale review dismissal, resolved
threads, strict up-to-date checks and empty bypass list. Keep other
required checks in place. Use `--branch` for a literal sandbox branch
in both commands and adapt the workflow's target consistently.
The audit checks configuration. Verify actual reviewer eligibility,
check provenance and enforcement separately on the host.

## Rehearse before activation

Run the tests from the repository root. They use disposable Git repositories,
a receive hook outside the candidate checkout and simulated host facts.

```bash
python3 -m unittest tests.checks.test_ci tests.checks.test_template_workflow \
  tests.checks.test_template_admission tests.checks.test_template_protection -v
```

1. Use an isolated repository with the reviewed verifier on the protected
   baseline and an eligible second owner. Confirm review coverage for the
   controls above and all template, component and lock paths.
2. Preserve the original settings. Review the disabled proposal, enable the
   approved sandbox rules and audit the resulting export. Never replace
   unrelated checks or change live release rules as part of a rehearsal.
3. Record one clean, approved merge and the actual push recheck. Exercise
   failed, cancelled, skipped, missing and wrong-source checks, changed
   controls, stale approvals, moved bases and bypass restrictions. Distinguish
   a failed comparison from a host refusal. Record the run, parents, tree
   and branch tip for each case.
4. Compare two proposals for the same new ID against one baseline. Check
   each against a pinned publisher snapshot, including a conflicting version
   with a recomputed lock. After the first reviewed merge, compare the
   second again against the new protected tip. A matching import still
   requires review. A changed published ID or a publisher mismatch fails.
   Isolated fixture paths need a separate comparison. A passing empty-root
   check provides no evidence about those fixtures.
5. Verify the personal examples still render. Restore temporary settings
   after the exercise. Keep shared publication closed until a reviewed
   release path verifies the approved source, tests and final tree. Stop
   publication on mismatch and revert policy changes through review.

## Optional independent admission check

For teams that need an independently operated decision outside repository
workflows, an external GitHub App can report `trusted template admission`.
This adds a third required check. Register and operate the provider separately
before adopting this profile. Keep its credentials outside repository jobs.
Use the dedicated App ID in both commands. The audit flags an existing
admission check when its expected App ID is omitted.

```bash
python3 scripts/checks/template_protection.py --app-id "$ADMISSION_APP_ID" > extended.json
python3 scripts/checks/template_protection.py --app-id "$ADMISSION_APP_ID" --audit exported.json
```

The repository supplies a read-only decision function and local tests.
It does not deploy an App or publish checks. Selecting this profile leaves
the ordinary workflow closed to new releases.

Use `scripts/checks/template_admission.py` from a separately controlled
installation. The controller calls `admit` with these inputs.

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
  separately. A GitHub final merge commit can have a different
  SHA from the test merge. Compare the approved tree with the final tree
  before exporting it. Stop downstream publication on a mismatch.

GitHub references include [PR merge events](https://docs.github.com/en/actions/reference/workflows-and-actions/events-that-trigger-workflows#pull_request),
[required checks](https://docs.github.com/en/pull-requests/how-tos/merge-and-close-pull-requests/troubleshooting-required-status-checks),
[available rules](https://docs.github.com/en/repositories/configuring-branches-and-merges-in-your-repository/managing-rulesets/available-rules-for-rulesets)
and [secure workflow use](https://docs.github.com/en/actions/reference/security/secure-use).

## Rehearse a reviewed batch

The optional [batch checker](../../../scripts/checks/template_release.py)
evaluates a publication or first import in an isolated, protected repository.
It does not change the default workflow or register a service. The ordinary
workflow above continues to block every new ID. This helper returns technical
evidence only. Keep the host review rule in force.

1. Use a separate policy change to bind the destination, permitted sources,
   release roles and approved batches. Review that change before testing any
   new assets. Keep the policy and test implementation on the protected base.
2. For a publisher, use a separately reviewed staging snapshot. For an
   import, verify the publisher identity and fixed revision, then make its
   approved Git objects available to the checker. If projecting a catalog
   subdirectory, verify the original commit and subtree IDs independently.
   A local commit ID alone cannot prove the publisher identity.
3. Call `check_release` from the protected checkout with the full baseline,
   event merge and topic commits. Supply `policy` as a mapping from each
   complete `frozenset` of approved asset IDs to its role (`publish` or
   `import`) and trusted catalog commit. Keep role, source, test commands
   and approval data out of the candidate. Use a full, current Git history.
4. Provide a trusted `test(role, source, batch)` callback that renders the
   verified inputs and checks the expected resources. It must return the
   boolean `True` after successful tests. An exception or any other return
   value blocks the release. A release PR can only contain that batch.
5. Check the current target tip and event identities in the host adapter.
   Handle errors as failures. New versions retain `review_required` even
   after technical checks succeed. Require the tested release evidence for
   that merge, then obtain independent approval through branch protection.
   The aggregate still needs explicit success for the exact event SHA.
6. Require a merge commit on an up-to-date branch. For a release the helper
   checks ordered parents and identical topic and merge trees. Recheck the
   actual pushed commit against its previous base and second parent.
   Stop downstream use unless its tree also matches the reviewed result.

The standard review model relies on protected workflows and trustworthy
owners. If a separate controller verifies authenticated host facts, keep
its review and run checks in addition to this batch comparison.
