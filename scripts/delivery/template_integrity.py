#!/usr/bin/env python3
"""Inspect versioned Git assets and propose records without modifying the repository."""
import argparse
from dataclasses import dataclass
import hashlib
from io import BytesIO
import json
import os
from pathlib import Path
import re
import subprocess
import sys

from common import ROOT
from template_inputs import Invalid, dependencies


LOCKS = "delivery/template-locks/"
VERSION = r"(?:0|[1-9][0-9]*)"
ASSET = re.compile(r"(?:templates/(?:helm|kustomize)|components/kustomize)/"
                   rf"[a-z0-9]+(?:-[a-z0-9]+)*/{VERSION}\.{VERSION}\.{VERSION}")
PREFIXES = (b"templates", b"components", b"delivery/template-locks")


def digest(blob):
    return "sha256:" + hashlib.sha256(blob).hexdigest()


def fingerprint(parts):
    return digest(json.dumps(parts, ensure_ascii=False, separators=(",", ":")).encode())


def git(repo, *args, data=b""):
    result = subprocess.run(["git", "--no-replace-objects", "-C", str(repo), *args], input=data,
                            env=dict(os.environ, GIT_NO_LAZY_FETCH="1"), capture_output=True)
    if result.returncode:
        raise Invalid("git_read_failed")
    return result.stdout


def managed_path(raw):
    folded = raw.lower().replace(b"\\", b"/")
    if not any(folded == p or folded.startswith(p + b"/") for p in PREFIXES):
        return None
    if not re.fullmatch(rb"[a-zA-Z0-9_./-]+", raw):
        raise Invalid("noncanonical_path")
    path = raw.decode("ascii")
    for part in path.split("/"):
        if part in ("", ".", "..") or part.endswith(".") or part.lower() == ".git":
            raise Invalid("noncanonical_path")
    if path.startswith(LOCKS) and path.endswith(".json"):
        asset = path[len(LOCKS):-5]
        relative = None
    else:
        parts = path.split("/", 4)
        if len(parts) != 5:
            raise Invalid("invalid_asset_path")
        asset, relative = "/".join(parts[:4]), parts[4]
    if not ASSET.fullmatch(asset):
        raise Invalid("invalid_asset_id")
    return asset, relative


def read_files(repo, rev):
    if rev == "index":
        listing = git(repo, "ls-files", "--stage", "--full-name", "-z")
    else:
        listing = git(repo, "ls-tree", "-rz", "--full-tree", rev)
    entries, names = [], {}
    for row in listing.split(b"\0"):
        if not row:
            continue
        header, path = row.split(b"\t", 1)
        name = managed_path(path)
        if name is None:
            continue
        if rev == "index":
            mode, oid, stage = header.split()
            if stage != b"0":
                raise Invalid("unmerged_index")
        else:
            mode, kind, oid = header.split()
            if kind != b"blob":
                raise Invalid("unsupported_object")
        if mode not in (b"100644", b"100755") or (name[1] is None and mode != b"100644"):
            raise Invalid("unsupported_mode")
        # A/B and a/C collide on some clients even when the leaf names differ.
        parts = path.split(b"/")
        for length in range(1, len(parts) + 1):
            prefix = b"/".join(parts[:length])
            if names.setdefault(prefix.lower(), prefix) != prefix:
                raise Invalid("ambiguous_path")
        entries.append((name, mode.decode(), oid))

    assets, locks = {}, {}
    if entries:
        request = b"".join(oid + b"\n" for _, _, oid in entries)
        stream = BytesIO(git(repo, "cat-file", "--batch", data=request))
        for (asset, relative), mode, oid in entries:
            info = stream.readline().split()
            if len(info) != 3 or info[:2] != [oid, b"blob"]:
                raise Invalid("unreadable_blob")
            blob = stream.read(int(info[2]))
            if stream.read(1) != b"\n":
                raise Invalid("incomplete_blob")
            if blob.startswith(b"version https://git-lfs.github.com/spec/"):
                raise Invalid("lfs_pointer")
            if relative is None:
                locks[asset] = blob
            else:
                assets.setdefault(asset, {})[relative] = (mode, blob)
    return assets, locks


def derive(assets):
    records, active = {}, set()

    def visit(asset):
        if asset in records:
            return records[asset]
        if asset in active:
            raise Invalid("dependency_cycle", asset)
        active.add(asset)
        files = [[mode, name, digest(blob)] for name, (mode, blob) in sorted(assets[asset].items())]
        tree = fingerprint(["file-tree/v1", files])
        try:
            edges = dependencies(asset, assets)
        except Invalid as error:
            raise Invalid(error.args[0], asset) from error
        deps = [[role, child, visit(child)["closure_sha256"]] for role, child in edges]
        active.remove(asset)
        records[asset] = {
            "schema_version": 1, "id": asset, "tree_sha256": tree, "dependencies": deps,
            "closure_sha256": fingerprint(["template-closure/v1", asset, tree, deps]),
        }
        return records[asset]

    for asset in sorted(assets):
        visit(asset)
    return records


def unique_keys(pairs):
    if len(dict(pairs)) != len(pairs):
        raise Invalid("duplicate_record_key")
    return dict(pairs)


def check_record(asset, raw, expected):
    if raw is None:
        return "missing_record"
    if expected is None:
        return "orphan_record"
    try:
        actual = json.loads(raw.decode("utf-8"), object_pairs_hook=unique_keys)
    except ValueError:
        return "invalid_record"
    # Compare types as well as values (JSON true is not a schema version).
    if json.dumps(actual, sort_keys=True) != json.dumps(expected, sort_keys=True):
        return "record_mismatch"
    return None


@dataclass
class Snapshot:
    revision: str
    records: dict
    locks: dict

    def issues(self, side, *, allow_missing=False):
        errors = []
        for asset in sorted(self.records.keys() | self.locks.keys()):
            reason = check_record(asset, self.locks.get(asset), self.records.get(asset))
            if reason and not (allow_missing and reason == "missing_record"):
                errors.append({"side": side, "id": asset, "reason": reason})
        return errors


def snapshot(repo, ref):
    if ref is None:
        revision = "index"
    elif not ref:
        raise Invalid("empty_revision")
    else:
        revision = git(repo, "rev-parse", "--verify", "--end-of-options", ref + "^{commit}").decode().strip()
    assets, locks = read_files(repo, revision)
    return Snapshot(revision, derive(assets), locks)


def changed_record(base, head, asset):
    if asset not in head.records:
        return "published_version_removed"
    old, new = base.records[asset], head.records[asset]
    if old["tree_sha256"] != new["tree_sha256"]:
        return "published_content_changed"
    if old["closure_sha256"] != new["closure_sha256"]:
        return "published_dependency_changed"
    if base.locks[asset] != head.locks.get(asset):
        return "published_record_changed"
    return None


def check_history(repo, original, added, retained, report):
    """Check local publication history and any independently retained snapshots."""
    issues = report["issues"]
    if added and git(repo, "rev-parse", "--is-shallow-repository").strip() == b"true":
        raise Invalid("incomplete_publication_history")
    for asset in added:
        prior = git(repo, "log", "--first-parent", "-1", "--format=%H", original.revision,
                    "--", asset, LOCKS + asset + ".json")
        if prior:
            issues.append({"side": "history", "id": asset, "reason": "previously_published_id"})
    report["retained"] = []
    for ref in retained:
        previous = snapshot(repo, ref)
        report["retained"].append(previous.revision)
        errors = previous.issues("history")
        if errors:
            issues.extend(errors)
            continue
        for asset in sorted(previous.records.keys() & set(added)):
            issues.append({"side": "history", "id": asset, "reason": "reserved_version"})
        for asset in sorted(previous.records.keys() & original.records.keys()):
            if changed_record(previous, original, asset):
                issues.append({"side": "history", "id": asset, "reason": "historical_mismatch"})


def check_authority(trusted, proposed, added):
    errors = trusted.issues("authority")
    if errors:
        return errors
    for asset in sorted(proposed.records):
        if asset not in trusted.records:
            if asset in added:
                errors.append({"side": "authority", "id": asset, "reason": "unknown_import"})
        elif changed_record(trusted, proposed, asset):
            errors.append({"side": "authority", "id": asset, "reason": "authority_mismatch"})
    return errors


def inspect(repo, action, *, head="HEAD", base=None, authority=None, retained=(), asset_id=None):
    """The caller chooses trusted refs. A self-consistent candidate has no approval authority."""
    report = {"schema_version": 1, "mode": "offline", "action": action, "status": "rejected", "issues": []}
    issues = report["issues"]
    side = "repository"
    try:
        if git(repo, "rev-parse", "--show-prefix").strip():
            raise Invalid("repository_root_required")
        if action != "scan":
            side = "base"
            if not base:
                raise Invalid("base_required")
            original = snapshot(repo, base)
            report["base"] = original.revision
            issues.extend(original.issues("base"))
            if issues:
                return report
        side = "head"
        proposed = snapshot(repo, head)
        report.update(head=proposed.revision, asset_count=len(proposed.records))
        if action == "scan":
            report["assets"] = [proposed.records[k] for k in sorted(proposed.records)]
            issues.extend(proposed.issues("head"))
            if not issues:
                report["status"] = "consistent" if proposed.records else "empty"
            return report

        added = sorted(proposed.records.keys() - original.records.keys())
        report["added"] = added
        for asset in sorted(original.records):
            reason = changed_record(original, proposed, asset)
            if reason:
                issues.append({"side": side, "id": asset, "reason": reason})
        issues.extend(proposed.issues("head", allow_missing=action == "record"))

        side = "history"
        check_history(repo, original, added, retained, report)
        if authority is not None:
            side = "authority"
            trusted = snapshot(repo, authority)
            report["authority"] = trusted.revision
            issues.extend(check_authority(trusted, proposed, added))
        if issues:
            return report
        if action == "record":
            side = "head"
            if asset_id not in added or asset_id in proposed.locks:
                raise Invalid("expected_unrecorded_new_version")
            report.update(status="proposed", record=proposed.records[asset_id])
        elif added:
            report["status"] = "review_required"
        else:
            report["status"] = "unchanged" if original.records else "empty"
    except Invalid as error:
        issue = {"side": side, "reason": error.args[0]}
        if len(error.args) > 1:
            issue["id"] = error.args[1]
        issues.append(issue)
    except (OSError, ValueError, TypeError, RecursionError, OverflowError):
        issues.append({"side": side, "reason": "unreadable_input"})
    return report


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", type=Path, default=ROOT, help="Local Git repository root")
    commands = parser.add_subparsers(dest="action", required=True)
    for action, help_text in (("scan", "Recompute records for one snapshot"),
                              ("record", "Print one proposed record for a new version"),
                              ("compare", "Check a candidate against an approved base")):
        command = commands.add_parser(action, help=help_text)
        revision = command.add_mutually_exclusive_group()
        revision.add_argument("--head", default="HEAD", help="Commit, branch or tag (default HEAD)")
        revision.add_argument("--staged", action="store_true", help="Use the current Git index as the candidate")
        if action != "scan":
            command.add_argument("--base", required=True, help="Trusted base commit, branch or tag")
            command.add_argument("--retained", action="append", default=[], help="Earlier trusted snapshot (repeatable)")
        if action == "compare":
            command.add_argument("--authority", help="Require imports to match this publisher snapshot")
        if action == "record":
            command.add_argument("--id", dest="asset_id", required=True, help="Exact new version directory")
    args = vars(parser.parse_args(argv))
    if args.pop("staged"):
        args["head"] = None
    result = inspect(**args)
    rejected = result["status"] == "rejected"
    stream = sys.stderr if rejected and args["action"] == "record" else sys.stdout
    print(json.dumps(result.get("record", result), indent=2), file=stream)
    return int(rejected)


if __name__ == "__main__":
    sys.exit(main())
