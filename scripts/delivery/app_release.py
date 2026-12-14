"""Prepare one digest-only personal dev release from checked main."""
import argparse
import json
import os
import re
import subprocess
import sys

import yaml

import additional_apps
from common import COMMIT, DIGEST, ROOT, Rejected, UniqueLoader, config, git, repo_path, run, load_yaml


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
        classic = (branch.get("protection") or {}).get("required_status_checks") or {}
        if required not in classic.get("contexts", []) or not classic.get("strict"):
            rules = json.loads(gh("api", "--paginate", "--slurp", f"repos/{repository}/rules/branches/main"))
            checks = [rule["parameters"] for page in rules for rule in page
                      if rule["type"] == "required_status_checks"]
            if not any(rule.get("strict_required_status_checks_policy") and
                       any(item["context"] == required for item in rule["required_status_checks"])
                       for rule in checks):
                summary(f"Manual merge available. Require '{required}' and up-to-date branches on main for auto-merge.")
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


def deployment_image(content, app):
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
    return documents, old, start, end


def replace_image(content, app, image):
    documents, old, start, end = deployment_image(content, app)
    token = content[start:end]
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
    path = repo_path(release_target(cfg, app))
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


def release_target(cfg, app):
    env = cfg["promotion"]["dev"]
    if app == cfg["application"]["release_name"]:
        return cfg["environments"][env]["release"]
    entry = cfg["additional_apps"][app]
    filename = entry["publish"].get("manifest", "workload.yaml")
    return f"apps/{app}/{entry['deployments'][env]}/{filename}"


def build_settings(entry):
    publish = entry.get("publish", {})
    return (entry.get("source_check"), entry.get("deployments"),
            publish.get("environment"), publish.get("manifest", "workload.yaml"))


def stale_build(cfg, app, source, base):
    """Check the history on main, including a source change followed by a revert."""
    if not COMMIT.fullmatch(source) or git("merge-base", source, base) != source:
        raise Rejected(f"{app}: expected a checked source commit on main")
    if app == cfg["application"]["release_name"]:
        paths = [*cfg["paths"]["application"], release_target(cfg, app)]
    else:
        entry = cfg["additional_apps"][app]
        paths = [f"apps/{app}", f":(exclude)apps/{app}/delivery.json"]
        # A different app's catalog edit or a policy-only change needs no rebuild.
        registration = [f"apps/{app}/delivery.json", "delivery/standard/config.json"]
        changes = git("diff", "--name-only", source, base, "--", *registration).splitlines()
        previous, _ = additional_apps.registration_changes(changes, source)
        if app in previous and build_settings(previous[app] or {}) != build_settings(entry):
            return True
    return bool(git("log", "-1", "--first-parent", "--format=%H", f"{source}..{base}", "--", *paths))


BOT_EMAIL = "41898282+github-actions[bot]@users.noreply.github.com"


def proposal_metadata(base, head, app, env, target):
    # GitHub's Update branch may add merge commits above the single bot commit.
    commits = git("rev-list", "--no-merges", f"{base}..{head}").splitlines()
    if len(commits) != 1 or git("diff", "--name-only", f"{base}...{head}").splitlines() != [target]:
        raise Rejected(f"Inspect unexpected commits or paths on delivery/apps/{app}/{env}")
    commit = commits[0]
    if (git("show", "-s", "--format=%ae", commit) != BOT_EMAIL
            or git("show", "-s", "--format=%s", commit) != f"release: update {app} in {env}"
            or git("diff", "--name-only", commit + "^", commit).splitlines() != [target]
            or git("rev-parse", f"{commit}:{target}") != git("rev-parse", f"{head}:{target}")):
        raise Rejected(f"Inspect manual changes on delivery/apps/{app}/{env}")
    source = git("show", "-s", "--format=%(trailers:key=Delivery-Source,valueonly)", commit)
    digest = git("show", "-s", "--format=%(trailers:key=Delivery-Digest,valueonly)", commit)
    build = git("show", "-s", "--format=%(trailers:key=Delivery-Build,valueonly)", commit)
    if not COMMIT.fullmatch(source) or not DIGEST.fullmatch(digest) or not re.fullmatch(r"[0-9]+[.][0-9]+", build):
        raise Rejected(f"Missing release metadata on delivery/apps/{app}/{env}. Review the legacy branch before retrying.")
    return source, digest, tuple(map(int, build.split(".")))


def check_proposal(cfg, branch, base, head, paths):
    if not branch.startswith("delivery/apps/"):
        return
    parts = branch.split("/")
    if len(parts) != 4 or parts[3] != cfg["promotion"]["dev"]:
        raise Rejected(f"Unexpected release branch: {branch}")
    app, env = parts[2:]
    target = release_target(cfg, app)
    if paths != [target]:
        raise Rejected(f"{branch} must change only {target}")
    source, digest, _ = proposal_metadata(base, head, app, env, target)
    if app == cfg["application"]["release_name"]:
        value = load_yaml(repo_path(target))
        if (source, digest) != (value["delivery"]["sourceCommit"], value["image"]["digest"]):
            raise Rejected("Release commit differs from the standard image identity")
        return  # The standard promotion gate checks the receipt and freshness.
    if stale_build(cfg, app, source, base):
        raise Rejected(f"Stale {app} release. Publish the current application on main.")
    image = f"ghcr.io/{os.environ['GITHUB_REPOSITORY'].lower()}/{app}@{digest}"
    original = run(["git", "show", f"{base}:{target}"], cwd=ROOT, capture_output=True).stdout
    if replace_image(original, app, image) != repo_path(target).read_text():
        raise Rejected(f"{branch} must only update the checked image digest")


def propose(app, digest):
    source = git("rev-parse", "HEAD")
    if not DIGEST.fullmatch(digest):
        raise Rejected("Expected a sha256 image digest")
    repository = os.environ["GITHUB_REPOSITORY"]
    git("fetch", "--no-tags", "origin", "+refs/heads/main:refs/remotes/origin/main")
    git("checkout", "--detach", "origin/main")
    base = git("rev-parse", "HEAD")
    cfg = config()
    roots = additional_apps.app_roots(cfg)
    if app not in roots or "publish" not in cfg["additional_apps"][app]:
        raise Rejected(f"Publication is not configured for {app}")
    if stale_build(cfg, app, source, base):
        summary(f"Skipped stale {app} build. Its inputs changed on main after {source}.")
        return
    policy = cfg["additional_apps"][app]["publish"]
    image = f"ghcr.io/{repository.lower()}/{app}@{digest}"
    target = update_manifest(app, cfg, image)
    if not git("diff", "--name-only"):
        summary(f"{app} already declares {image}.")
        return
    propose_dev(app, policy["environment"], target, source, base, image, policy.get("merge_policy", "manual"))


def check_main(base):
    if git("ls-remote", "origin", "refs/heads/main").split()[0] != base:
        raise Rejected("main changed while preparing the release. Rerun the publication.")


def propose_dev(app, env, target, source, base, image, policy):
    if git("diff", "--name-only", "HEAD").splitlines() != [target]:
        raise Rejected("Expected a digest-only working tree")
    repository = os.environ["GITHUB_REPOSITORY"]
    digest = image.rsplit("@", 1)[1]
    branch = f"delivery/apps/{app}/{env}"
    ref = "refs/heads/" + branch
    remote = git("ls-remote", "--heads", "origin", ref)
    old = remote.split()[0] if remote else ""
    pulls = json.loads(gh("api", "--method", "GET", f"repos/{repository}/pulls", "-f", "state=open",
                          "-f", "base=main", "-f", f"head={repository.split('/')[0]}:{branch}"))
    pr = pulls[0] if pulls else None
    title = f"release: update {app} in {env}"
    if pr and (pr["head"]["sha"] != old or (pr["head"]["repo"] or {}).get("full_name") != repository):
        raise Rejected(f"Inspect mismatched release PR: {pr['html_url']}")
    # Run numbers order rebuilds of the same SHA only. Across SHAs use Git ancestry.
    attempt = os.getenv("PUBLISH_ATTEMPT") or os.environ["GITHUB_RUN_ATTEMPT"]
    build = (int(os.environ["GITHUB_RUN_NUMBER"]), int(attempt))
    previous = None
    prior_build = None
    if old:
        git("fetch", "--no-tags", "origin", ref)
        if git("rev-parse", "FETCH_HEAD") != old:
            raise Rejected(f"Concurrent update on {branch}. Rerun the publication.")
        if git("merge-base", old, base) != old:
            previous, prior_digest, prior_build = proposal_metadata(base, old, app, env, target)
            if (git("merge-base", previous, source) != previous
                    or (previous == source and prior_build > build)):
                git("restore", "--", target)
                summary(f"Skipped older {app} build {source}. {branch} already proposes {previous}.")
                return
            if previous == source and prior_build == build and prior_digest != digest:
                raise Rejected(f"Conflicting digest from the same build on {branch}")
        else:
            # A merged PR may retain a GitHub Update branch merge at its tip.
            author = git("log", "-1", "--first-parent", "--no-merges", "--format=%ae %s", old)
            if pr or author != f"{BOT_EMAIL} {title}":
                raise Rejected(f"Inspect unexpected merged branch {branch} before retrying")
    git("add", "--", target)
    if (previous == source and prior_build == build and git("merge-base", base, old) == base
            and git("rev-parse", old + "^{tree}") == git("write-tree")):
        head = old
        git("restore", "--staged", "--worktree", "--", target)
    else:
        git("config", "user.name", "github-actions[bot]")
        git("config", "user.email", BOT_EMAIL)
        metadata = (f"Delivery-Source: {source}\nDelivery-Digest: {digest}\n"
                    f"Delivery-Build: {build[0]}.{build[1]}")
        git("commit", "-m", title, "-m", metadata)
        head = git("rev-parse", "HEAD")
    check_main(base)
    if pr and pr.get("auto_merge") and (head != old or policy == "manual"):
        gh("pr", "merge", pr["html_url"], "--disable-auto")
    if head != old:
        git("push", f"--force-with-lease={ref}:{old}", "origin", f"{head}:{ref}")
        check_main(base)
    body = f"Deploy {app} to {env}.\n\nImage: `{image}`\n\nChecked source: `{source}`"
    try:
        if pr:
            url = pr["html_url"]
            gh("api", "--method", "PATCH", f"repos/{repository}/pulls/{pr['number']}", "-f", f"body={body}")
        else:
            url = gh("pr", "create", "--repo", repository, "--base", "main", "--head", branch,
                     "--title", title, "--body", body)
    except (OSError, subprocess.CalledProcessError):
        summary(f"Branch {branch} pushed at {head}. Check the PR and token permissions, "
                "then rerun only this proposal job to reuse the published image.")
        raise
    summary(f"Dev release: {app} -> {env} | source={source} | image={image} | head={head}")
    merge_policy(url, head, policy)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("app")
    parser.add_argument("digest")
    args = parser.parse_args()
    try:
        propose(args.app, args.digest)
    except (ValueError, KeyError, OSError, subprocess.CalledProcessError) as error:
        sys.exit(f"Release failed: {getattr(error, 'stderr', '') or error}")
