"""Preview an earlier dev image from main or propose it for manual review."""
import argparse
from dataclasses import dataclass
import json
import os
from pathlib import PurePosixPath
import re
import subprocess
import sys
import zipfile

import yaml

import additional_apps
from app_release import (BOT_EMAIL, check_main, deployment_image, gh, release_target,
                         replace_image, summary, update_manifest)
from common import (COMMIT, IDENTITY_FIELDS, ROOT, Rejected, UniqueLoader, config,
                    git, identity, repo_path, validate_release)
from gitops import render_environment
from image_receipt import require_published


@dataclass(frozen=True)
class Rollback:
    app: str
    environment: str
    path: str
    current: str
    selected: str
    old_image: str
    image: str
    content: str
    historical_path: str

    @property
    def branch(self):
        return f"delivery/rollback/{self.app}/{self.environment}/{self.current}/{self.selected}"


def read_file(revision, path):
    return subprocess.check_output(["git", "cat-file", "blob", f"{revision}:{path}"], cwd=ROOT).decode()


def release_data(content):
    return validate_release(yaml.load(content, Loader=UniqueLoader))


def image_ref(content, app, standard):
    if not standard:
        return deployment_image(content, app)[1]
    image = release_data(content)["image"]
    return f"{image['repository']}@{image['digest']}"


def restore_identity(current, historical, repository):
    value = release_data(current)
    earlier = release_data(historical)
    if earlier["delivery"]["sourceRepository"] != repository or "promotion" in earlier:
        raise Rejected("Choose a dev publication from this repository")
    restored = identity(earlier)
    for group, fields in IDENTITY_FIELDS.items():
        if not all(key in earlier[group] for key in fields):
            raise Rejected("Historical release lacks complete publication metadata")
        value[group].update(restored[group])
    return yaml.safe_dump(value, sort_keys=False)


def registered_manifest(revision, app, dev):
    """Read the dev registration at a move boundary without checking out old code."""
    descriptor = f"apps/{app}/delivery.json"
    catalog = "delivery/standard/config.json"
    files = git("ls-tree", "--name-only", revision, "--", descriptor, catalog).splitlines()
    cfg = json.loads(read_file(revision, catalog)) if catalog in files else {}
    if cfg.get("promotion", {}).get("dev", dev) != dev:
        return None
    entry = cfg.get("additional_apps", {}).get(app)
    if descriptor in files:
        if entry is not None:
            raise Rejected(f"Ambiguous registration for {app} at {revision}")
        entry = json.loads(read_file(revision, descriptor))
    if not entry or entry.get("publish", {}).get("environment") != dev:
        return None
    folder = entry["deployments"][dev]
    filename = entry["publish"].get("manifest", "workload.yaml")
    for part in (folder, filename):
        path = PurePosixPath(part)
        if not path.parts or path.is_absolute() or ".." in path.parts or str(path) != part:
            raise Rejected(f"Invalid historical manifest path for {app} at {revision}")
    return f"apps/{app}/{folder}/{filename}"


def manifest_history(base, app, dev, path):
    """Walk first-parent path segments. Only a registered, exact move joins two segments."""
    while True:
        # One literal file gives one NUL-separated commit, status and filename per change.
        log = git("--literal-pathspecs", "log", "--first-parent", "--no-renames",
                  "--format=%H", "--name-status", "-z", base, "--", path)
        fields = iter(log.rstrip("\0").split("\0") if log else [])
        for sha, status, name in zip(fields, fields, fields, strict=True):
            if name != path or status.strip() not in ("A", "M"):
                return
            yield sha, path
            if status.strip() == "A":
                break
        else:
            return

        # Never splice in an older incarnation of a deleted/recreated file.
        parents = git("rev-list", "-1", "--parents", sha).split()
        if len(parents) < 2 or registered_manifest(sha, app, dev) != path:
            return
        base = parents[1]
        old = registered_manifest(base, app, dev)
        if not old or old == path:
            return
        change = git("--literal-pathspecs", "diff", "--name-status", "-z",
                     "--find-renames=100%", base, sha, "--", old, path)
        if change != f"R100\0{old}\0{path}\0":
            return
        path = old


def plan(cfg, app, base, selection, repository):
    standard = app == cfg["application"]["release_name"]
    if not standard and (app not in additional_apps.app_roots(cfg)
                         or "publish" not in cfg["additional_apps"][app]):
        raise Rejected(f"Choose a registered dev publication: {app}")
    path = release_target(cfg, app)
    if standard:
        commits = git("log", "--first-parent", "--format=%H", base, "--", path).splitlines()
        history = [(sha, path) for sha in commits]
    else:
        history = list(manifest_history(base, app, cfg["promotion"]["dev"], path))
    if len(history) < 2:
        raise Rejected(f"No earlier main release for {app} at {path}")
    current = read_file(base, path)
    old_image = image_ref(current, app, standard)
    if selection == "previous":
        selected = next((item for item in history[1:]
                         if image_ref(read_file(*item), app, standard) != old_image), None)
        if not selected:
            raise Rejected(f"No previous distinct image for {app}")
    else:
        matches = [item for item in history[1:] if item[0].startswith(selection)]
        if not re.fullmatch("[0-9a-f]{7,40}", selection) or len(matches) != 1:
            raise Rejected("Select an earlier, unambiguous main release commit for this app")
        selected = matches[0]
    historical = read_file(*selected)
    image = image_ref(historical, app, standard)
    if image == old_image:
        raise Rejected(f"{app} already uses {image}")
    expected = f"ghcr.io/{repository.lower()}/{app}"
    if any(ref.rsplit("@", 1)[0] != expected for ref in (old_image, image)):
        raise Rejected(f"Expected both releases to use {expected}")
    if standard:
        content = restore_identity(current, historical, repository)
    else:
        content = replace_image(current, app, image)
    return Rollback(app, cfg["promotion"]["dev"], path, history[0][0], selected[0],
                    old_image, image, content, selected[1])


def validate_change(proposal, base, head):
    paths = git("diff", "--no-renames", "--name-only", base, head, "--").splitlines()
    path = proposal.path
    if (paths != [path] or read_file(head, path) != proposal.content
            or git("ls-tree", head, "--", path).split()[0] != "100644"):
        raise Rejected("Rollback must restore only the selected dev image and its release identity")


def check_rollback(cfg, branch, base, head):
    repository = os.environ["GITHUB_REPOSITORY"]
    if os.getenv("PR_REPOSITORY") != repository:
        raise Rejected("Rollback must originate in the same repository")
    parts = branch.split("/")
    if len(parts) != 6 or not COMMIT.fullmatch(parts[-1]):
        raise Rejected("Use the delivery rollback workflow to prepare this branch")
    proposal = plan(cfg, parts[2], base, parts[-1], repository)
    if proposal.branch != branch:
        raise Rejected("The dev target changed. Preview a fresh rollback from main.")
    validate_change(proposal, base, head)
    if proposal.app == cfg["application"]["release_name"]:
        require_published(repository, release_data(proposal.content))
    print(f"PASS: validated dev rollback for {proposal.app} to {proposal.image}")


def open_pr(proposal, base, repository, body):
    ref = "refs/heads/" + proposal.branch
    check_main(base)
    remote = git("ls-remote", "--heads", "origin", ref)
    if remote:
        git("fetch", "--no-tags", "origin", ref)
        head = git("rev-parse", "FETCH_HEAD")
        if head != remote.split()[0]:
            raise Rejected("The rollback branch moved. Review it before retrying.")
        validate_change(proposal, git("merge-base", base, head), head)
    else:
        git("add", "--", proposal.path)
        git("config", "user.name", "github-actions[bot]")
        git("config", "user.email", BOT_EMAIL)
        git("commit", "-m", f"rollback: restore {proposal.app} in {proposal.environment} from {proposal.selected}")
        head = git("rev-parse", "HEAD")
        validate_change(proposal, base, head)
        git("push", "origin", f"{head}:{ref}")
    check_main(base)
    owner = repository.split("/")[0]
    pulls = json.loads(gh("api", "--method", "GET", f"repos/{repository}/pulls", "-f", "state=open",
                          "-f", "base=main", "-f", f"head={owner}:{proposal.branch}"))
    if pulls:
        pr = pulls[0]
        if pr["head"]["sha"] != head or pr.get("auto_merge"):
            raise Rejected(f"Review unexpected head or auto-merge on {pr['html_url']}")
        return pr["html_url"]
    return gh("pr", "create", "--repo", repository, "--base", "main", "--head", proposal.branch,
              "--title", f"rollback: {proposal.app} in {proposal.environment} to {proposal.selected[:12]}",
              "--body", body)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("app")
    parser.add_argument("--to", default="previous", help="previous or a main release commit")
    parser.add_argument("--pr", action="store_true", help="Create a manual PR from the main workflow")
    args = parser.parse_args()
    cfg = config()
    base = git("rev-parse", "HEAD")
    repository = os.environ["GITHUB_REPOSITORY"]
    proposal = plan(cfg, args.app, base, args.to, repository)
    body = (f"Dev rollback for {args.app} in {proposal.environment}.\n\n"
            f"Current: {proposal.old_image}\n\nRestore: {proposal.image}\n\n"
            f"Main release commit: {proposal.selected}\n\nHistorical manifest: {proposal.historical_path}\n\n"
            f"Manifest to update: {proposal.path}\n\n"
            "Review the digest and compatibility with current settings before merging.")
    summary(body)
    if not args.pr:
        summary("Preview only. Use the main release commit above to pin the target. "
                "Registry availability and receipt checks run on PR creation.")
        return
    if (os.getenv("GITHUB_REF") != "refs/heads/main" or os.getenv("GITHUB_SHA") != base
            or os.getenv("GITHUB_EVENT_NAME") != "workflow_dispatch" or not os.getenv("GH_TOKEN")
            or git("status", "--porcelain", "--untracked-files=no")):
        raise Rejected("Run delivery rollback on clean main with DELIVERY_PR_TOKEN configured")
    check_main(base)
    try:
        subprocess.run(["docker", "buildx", "imagetools", "inspect", proposal.image],
                       stdout=subprocess.DEVNULL, check=True)
    except subprocess.CalledProcessError as error:
        raise Rejected(f"Cannot resolve {proposal.image}. Check GHCR visibility and image retention.") from error
    if args.app == cfg["application"]["release_name"]:
        require_published(repository, release_data(proposal.content))
        repo_path(proposal.path).write_text(proposal.content)
        render_environment(cfg, proposal.environment)
    else:
        update_manifest(args.app, cfg, proposal.image)
    summary("Manual rollback PR: " + open_pr(proposal, base, repository, body))


if __name__ == "__main__":
    try:
        main()
    except (ValueError, KeyError, OSError, subprocess.CalledProcessError, yaml.YAMLError, zipfile.BadZipFile) as error:
        sys.exit(f"Rollback failed: {getattr(error, 'stderr', '') or error}")
