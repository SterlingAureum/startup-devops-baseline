# Check shared template versions offline

Use this tool to review a proposed publication or import in a local Git
repository. It reads Git objects, prints JSON and never changes the worktree,
index, refs or approval rules. It does not sign, publish or approve releases.
Run the checker from a reviewed checkout with Python 3.10+ and PyYAML.
The default repository is the checkout containing the script.

```bash
python3 scripts/delivery/template_integrity.py scan
python3 scripts/delivery/template_integrity.py compare --base origin/main --head HEAD
```

An ordinary personal checkout returns `empty` until versioned assets exist.
The current per-app Helm and Kustomize directories, release files and
`delivery.json` require no migration. The included `sample/` is a separate
example with placeholder images. It is outside the active publication roots.

## Review procedure

1. Obtain the approved base and proposed merge result independently. Fetch
   sufficient history and pin the reviewed revisions. Read the resolved
   commit IDs in the output. Rerun if either side changes.
2. Run `scan --head <ref>` to compare a tree with its own records. A
   `consistent` result can also occur after both a template and its record
   were rewritten together. Always use `compare` for publication review.
3. Run `compare --base <trusted-ref> --head <candidate-ref>`. An unchanged
   published set returns `unchanged`. New IDs with valid records return
   `review_required`. A maintainer must still review and test them. These
   results and `empty` return exit code 0. A rejected comparison returns 1
   with issue codes and the affected side.
4. Use `--authority <publisher-ref>` for an import. This requires each added
   ID to exist in that verified publisher snapshot and compares overlapping
   records byte for byte. Use `--retained <historical-ref>` repeatedly to
   check earlier snapshots and reserve retired IDs. These refs must be
   available locally. The caller supplies their trusted provenance.
5. Compare the final merged snapshot again. Switching an application to an
   approved version, scaling it or restoring a previous selection can all
   return `unchanged`. Review the consumer's rendered resources and runtime
   acceptance separately.

Each new ID is checked against the base's first-parent history. A shallow
repository cannot establish availability of new versions. The tool cannot
recover history that was removed from the repository and the supplied
snapshots. A damaged base blocks comparison and record generation. Recover
the exact approved bytes from an independent known-good snapshot and review
that repair separately. Never bootstrap trust by recalculating the damaged
base's records.

## Try a new release in an isolated repository

From the baseline root, copy just the sample to a temporary Git repository.
The initial records come from the offline rendering examples. The Helm
chart, Kustomize base and Kustomize component are independent versioned
assets.

```bash
tool="$PWD/scripts/delivery/template_integrity.py"
lab="$(mktemp -d)"
cp -R delivery/examples/template-integrity/sample/. "$lab/"
git -C "$lab" init -q
git -C "$lab" add -f -- templates components delivery apps
git -C "$lab" -c user.name=Example -c user.email=example@example.invalid commit -qm "Example publication"
python3 "$tool" --repo "$lab" scan
```

Prepare another version of the Kustomize base. The application still
selects `1.0.0`. Use `--staged` to review the index before committing.
Unstaged edits, untracked caches and ignored files are absent from that
snapshot. Check exactly what Git staged, including any intended `Chart.lock`.

```bash
id=templates/kustomize/http-service/1.1.0
cp -R "$lab/templates/kustomize/http-service/1.0.0" "$lab/$id"
sed -i 's/minReadySeconds: 0/minReadySeconds: 5/' "$lab/$id/deployment.yaml"
git -C "$lab" add -- "$id"
record="delivery/template-locks/$id.json"
mkdir -p "$lab/$(dirname "$record")"
(
  set -eC
  python3 "$tool" --repo "$lab" record --base HEAD --staged --id "$id" > "$lab/$record"
  git -C "$lab" add -- "$record"
  python3 "$tool" --repo "$lab" compare --base HEAD --staged
)
```

Expect `review_required` for that ID. The `record` command prints only one
new record on success. It refuses existing records and published IDs.
Shell redirection opens a file before running a command. Keep noclobber
enabled and check the exit status before staging. For several new assets,
generate a record for each one, then compare the complete candidate.

To exercise all three render layouts, work inside the disposable copy.
The wrapper build creates local chart artifacts. Leave them out of Git.

```bash
(
  cd "$lab"
  app=apps/echo-api/prod
  helm dependency build --skip-refresh "$app/helm"
  helm template example "$app/helm" -f "$app/helm/app/values.yaml" \
    -f "$app/helm/env/values.yaml" -f "$app/helm/release.values.yaml"
  helm template example templates/helm/http-service/1.0.0 \
    --set appName=echo-api,replicas=5 \
    --set image.repository=registry.example.invalid/example/echo-api \
    --set-string image.digest="sha256:$(printf 'a%.0s' {1..64})"
  kubectl kustomize "$app/kustomize"
)
```

The wrapper selects its exact local child in `Chart.yaml` and `Chart.lock`.
Direct Helm consumers choose a chart path and ordered values. Kustomize
consumers choose the base in `resources`. Change one target at a time.
To restore a selection, preserve the target's current capacity and other
approved environment inputs.

## Record format and limits

The supported ID forms are `templates/helm/<family>/<version>`,
`templates/kustomize/<family>/<version>` and
`components/kustomize/<family>/<version>`. Use lowercase alphanumeric
families with single hyphens between words and exact numeric `MAJOR.MINOR.PATCH`
versions. Keep drafts, generated archives and mutable release notes outside
these roots. The record is `delivery/template-locks/<id>.json`.

- `H` is SHA-256 written as `sha256:` followed by lowercase hexadecimal.
  Structured inputs use compact UTF-8 JSON arrays without a trailing newline.
- Each file entry is `[mode, relative_path, H(raw_blob)]`. Sort by relative
  ASCII path. Include every tracked file, even comments and documentation.
  `tree_sha256` is `H(["file-tree/v1", entries])`.
- Each dependency is `[role, id, closure_sha256]`. Process local chart
  dependencies in declaration order and Kustomize resources, bases and
  components in that order, retaining list order. Roles are `chart`, `base`
  and `component`. The recursive digest is
  `H(["template-closure/v1", id, tree_sha256, dependencies])`.
- Existing record bytes are immutable, including whitespace. Files use
  Git mode `100644` or `100755`. Records use `100644`. Unsupported paths,
  case collisions, symlinks, submodules, LFS pointers and cycles are rejected.
- Published charts use `apiVersion: v2` chart metadata. Local `file://` dependencies
  must point to other managed charts with exact pins matching `Chart.lock`.
  The tool checks pin fields and digest syntax. Run Helm separately to
  validate its own lock digest and build. Vendored subcharts, remote charts
  and dynamic plugins are outside this source format.
- Kustomize can reference exact managed bases and components. Keep patch
  files and generator inputs inside their owning version. The checker
  admits a static subset and rejects unrecognized input mechanisms.
  It does not render or execute candidate code.

The [merge protection guide](protection.md) explains the two standard
Actions checks, independent owner review, import rehearsal and optional
external check. Publishing new shared versions remains closed by default.
