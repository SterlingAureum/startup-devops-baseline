"""Prepare one digest-only personal dev release from checked main."""
import argparse
import json
import os
from pathlib import Path
import subprocess
import sys

import yaml

import additional_apps
from common import DIGEST, ROOT, Rejected, UniqueLoader, config, git, repo_path, run, load_yaml


def summary(message):
    print(message)
    if os.getenv("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a") as output:
            print(message, file=output)


def gh(*args):
    return run(["gh", *args], cwd=ROOT, capture_output=True).stdout.strip()


def merge_policy(url, head, policy):
    summary(f"Release PR: {url}")
    if policy == "manual":
        summary("Manual merge selected. Review the release PR.")
        return
    if policy != "auto":
        raise Rejected("merge_policy must be manual or auto")
    repository = os.environ["GITHUB_REPOSITORY"]
    try:
        settings = json.loads(gh("api", f"repos/{repository}"))
        if not settings.get("allow_auto_merge"):
            summary("Manual merge available. Enable Allow auto-merge in repository settings.")
            return
        required = "delivery quality-gates"
        branch = json.loads(gh("api", f"repos/{repository}/branches/main"))
        classic = ((branch.get("protection") or {}).get("required_status_checks") or {}).get("contexts", [])
        if required not in classic:
            rules = json.loads(gh("api", "--paginate", "--slurp", f"repos/{repository}/rules/branches/main"))
            contexts = {item["context"] for page in rules for rule in page
                        if rule["type"] == "required_status_checks"
                        for item in rule["parameters"]["required_status_checks"]}
            if required not in contexts:
                summary(f"Manual merge available. Require '{required}' on main to use auto-merge.")
                return
        methods = {"squash": "allow_squash_merge", "merge": "allow_merge_commit", "rebase": "allow_rebase_merge"}
        method = next((name for name, setting in methods.items() if settings.get(setting)), None)
        if not method:
            summary("Manual merge available. Check the repository merge methods.")
            return
        gh("pr", "merge", url, "--auto", "--match-head-commit", head, "--" + method)
        summary("Automatic merge requested under the repository's required checks and reviews.")
    except subprocess.CalledProcessError as error:
        summary(f"Automatic merge unavailable. Review the PR manually. GitHub: {(error.stderr or '').strip()}")


def field(node, key):
    for label, value in node.value:
        if label.value == key:
            return value
    raise Rejected(f"Missing {key} in release manifest")


def replace_image(content, app, image):
    # Use YAML source marks so unrelated resources, quoting and comments survive.
    documents = list(yaml.load_all(content, Loader=UniqueLoader))
    nodes = list(yaml.compose_all(content))
    matches = []
    for doc, node in zip(documents, nodes):
        if not doc or doc.get("kind") != "Deployment" or doc["metadata"]["name"] != app:
            continue
        pod = field(field(field(node, "spec"), "template"), "spec")
        for container in field(pod, "containers").value:
            if field(container, "name").value == app:
                matches.append(field(container, "image"))
    if len(matches) != 1:
        raise Rejected(f"Expected one Deployment/{app} with container {app} in the release manifest")
    node = matches[0]
    old = node.value
    if not isinstance(old, str) or len(old.split("@")) != 2 or not DIGEST.fullmatch(old.split("@")[1]):
        raise Rejected(f"{app}: expected a pinned source image, got {old}")
    start, end = node.start_mark.index, node.end_mark.index
    token = content[start:end]
    if token not in (old, "'" + old + "'", '"' + old + '"'):
        raise Rejected(f"{app}: use a literal image value on the target container")
    updated = content[:start] + token.replace(old, image) + content[end:]
    # Reparse independent expected values so anchors cannot update two workloads.
    for doc in documents:
        if doc and doc.get("kind") == "Deployment" and doc["metadata"]["name"] == app:
            containers = doc["spec"]["template"]["spec"]["containers"]
            for index, container in enumerate(containers):
                if container["name"] == app:
                    containers[index] = dict(container, image=image)
    if list(yaml.load_all(updated, Loader=UniqueLoader)) != documents:
        raise Rejected("Release would affect more than the target container")
    return updated


def rendered(folder):
    content = run(["kubectl", "kustomize", str(folder)], capture_output=True).stdout
    return [doc for doc in yaml.load_all(content, Loader=UniqueLoader) if doc]


def update_manifest(app, cfg, image):
    entry = cfg["additional_apps"][app]
    settings = entry["publish"]
    env = settings["environment"]
    folder = repo_path(f"apps/{app}/" + entry["deployments"][env])
    path = folder / settings.get("manifest", "workload.yaml")
    if path.resolve() != path or not path.is_relative_to(folder) or not path.is_file():
        raise Rejected(f"Expected a release manifest inside {folder}: {path}")
    before = rendered(folder)
    workload = [c for d in before if d["kind"] == "Deployment" and d["metadata"]["name"] == app
                for c in d["spec"]["template"]["spec"]["containers"] if c["name"] == app]
    if len(workload) != 1:
        raise Rejected(f"Expected one rendered {app} Deployment and container in {folder}")
    original = path.read_bytes().decode()
    updated = replace_image(original, app, image)
    workload[0]["image"] = image
    try:
        path.write_bytes(updated.encode())
        after = rendered(folder)
        if after != before:
            raise Rejected("Rendered release must change only the selected container to the published digest")
        additional_apps.check_deployments(after, load_yaml(repo_path(additional_apps.LIMIT_RANGE)))
    except Exception:
        path.write_bytes(original.encode())
        raise
    return path.relative_to(ROOT).as_posix()


def propose(app, digest):
    source = git("rev-parse", "HEAD")
    if not DIGEST.fullmatch(digest):
        raise Rejected("Expected a sha256 image digest")
    repository = os.environ["GITHUB_REPOSITORY"]
    git("fetch", "--no-tags", "origin", "+refs/heads/main:refs/remotes/origin/main")
    git("merge-base", "--is-ancestor", source, "origin/main")
    if git("diff", "--name-only", source, "origin/main", "--", f"apps/{app}", "delivery/standard/config.json"):
        summary(f"Skipped stale {app} build. Its inputs changed on main after {source}.")
        return
    git("checkout", "--detach", "origin/main")
    base = git("rev-parse", "HEAD")
    cfg = config()
    roots = additional_apps.app_roots(cfg)
    if app not in roots or "publish" not in cfg["additional_apps"][app]:
        raise Rejected(f"Publication is not configured for {app}")
    policy = cfg["additional_apps"][app]["publish"]
    image = f"ghcr.io/{repository.lower()}/{app}@{digest}"
    target = update_manifest(app, cfg, image)
    if not git("diff", "--name-only"):
        summary(f"{app} already declares {image}.")
        return
    if git("diff", "--name-only").splitlines() != [target]:
        raise Rejected("Expected a digest-only working tree")
    env = policy["environment"]
    branch = f"delivery/apps/{app}/{env}"
    ref = "refs/heads/" + branch
    remote = git("ls-remote", "--heads", "origin", ref)
    old = remote.split()[0] if remote else ""
    pulls = json.loads(gh("api", "--method", "GET", f"repos/{repository}/pulls", "-f", "state=open",
                          "-f", "base=main", "-f", f"head={repository.split('/')[0]}:{branch}"))
    pr = pulls[0] if pulls else None
    title = f"release: update {app} in {env}"
    if old:
        git("fetch", "--no-tags", "origin", ref)
        if git("rev-parse", "FETCH_HEAD") != old or git("show", "-s", "--format=%s", old) != title:
            raise Rejected(f"Inspect concurrent or manual changes on {branch}")
        changed = git("diff", "--name-only", old + "^", old).splitlines()
        if changed != [target]:
            raise Rejected(f"Unexpected changes on release branch {branch}")
    if pr and (pr["head"]["sha"] != old or pr["head"]["repo"]["full_name"] != repository):
        raise Rejected(f"Inspect mismatched release PR: {pr['html_url']}")
    if pr and pr.get("auto_merge"):
        gh("pr", "merge", pr["html_url"], "--disable-auto")
    git("add", "--", target)
    tree = git("write-tree")
    if old and git("rev-parse", old + "^{tree}") == tree and git("rev-parse", old + "^") == base:
        head = old
    else:
        git("config", "user.name", "github-actions[bot]")
        git("config", "user.email", "41898282+github-actions[bot]@users.noreply.github.com")
        git("commit", "-m", title)
        head = git("rev-parse", "HEAD")
        if git("ls-remote", "origin", "refs/heads/main").split()[0] != base:
            raise Rejected("main changed while preparing the release. Rerun the publication.")
        git("push", f"--force-with-lease={ref}:{old}", "origin", f"{head}:{ref}")
    body = f"Deploy {app} to {env}.\n\nImage: `{image}`\n\nChecked source: `{source}`"
    if pr:
        url = pr["html_url"]
        gh("api", "--method", "PATCH", f"repos/{repository}/pulls/{pr['number']}", "-f", f"body={body}")
    else:
        url = gh("pr", "create", "--repo", repository, "--base", "main", "--head", branch,
                 "--title", title, "--body", body)
    merge_policy(url, head, policy.get("merge_policy", "manual"))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("app")
    parser.add_argument("digest")
    args = parser.parse_args()
    try:
        propose(args.app, args.digest)
    except (ValueError, KeyError, OSError, subprocess.CalledProcessError) as error:
        sys.exit(f"Release failed: {getattr(error, 'stderr', '') or error}")
