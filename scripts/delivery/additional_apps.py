"""Offline checks for registered Kustomize applications."""
from decimal import Decimal
import json
import re

import yaml

from common import DIGEST, Rejected, UniqueLoader, git, load_yaml, repo_path, run


LIMIT_RANGE = "platform/security/namespace-guardrails/startup-apps/limit-range.yaml"


def app_roots(cfg, *, tree=None):
    roots = {}
    for name, entry in cfg.get("additional_apps", {}).items():
        if not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", name):
            raise Rejected(f"Invalid additional application name: {name}")
        root = f"apps/{name}/"
        if root.rstrip("/") == cfg["application"]["directory"].rstrip("/"):
            raise Rejected(f"Duplicate application: {name}")
        if not isinstance(entry, dict):
            raise Rejected(f"{name}: expected an application settings object")
        profiles = entry.get("required_profiles", [])
        if not isinstance(profiles, list) or any(not isinstance(p, str) or not p for p in profiles):
            raise Rejected(f"{name}: required_profiles must list GitOps root source paths")
        if "namespace" in entry and (not isinstance(entry["namespace"], str) or not entry["namespace"]):
            raise Rejected(f"{name}: expected a deployment namespace")
        if "source_check" in entry:
            command = entry["source_check"]
            if not isinstance(command, list) or not command or not all(isinstance(v, str) and v for v in command):
                raise Rejected(f"{name}: source_check requires a command and arguments")
        elif "publish" in entry:
            raise Rejected(f"{name}: publish requires source_check for a local build")
        deployments = entry.get("deployments")
        if not deployments or not isinstance(deployments, dict):
            raise Rejected(f"{name}: configure at least one deployment")
        app_dir = repo_path(root, tree).resolve()
        for env, path in deployments.items():
            if env not in cfg["environments"] or not isinstance(path, str) or not path:
                raise Rejected(f"{name}: invalid deployment {env}")
            directory = repo_path(root + path, tree).resolve()
            if directory == app_dir or not directory.is_relative_to(app_dir):
                raise Rejected(f"{name}: deployment must be a subdirectory of the app")
            if not directory.is_dir() or path != directory.relative_to(app_dir).as_posix():
                raise Rejected(f"{name}: invalid deployment directory {path}")
        if "publish" in entry:
            policy = entry["publish"]
            if not isinstance(policy, dict) or set(policy) - {"environment", "merge_policy", "manifest"}:
                raise Rejected(f"{name}: invalid publish settings")
            env = policy.get("environment")
            if env not in deployments or env != cfg["promotion"]["dev"]:
                raise Rejected(f"{name}: publish.environment must be the registered dev target")
            if policy.get("merge_policy", "manual") not in ("auto", "manual"):
                raise Rejected(f"{name}: merge_policy must be manual or auto")
            target = repo_path(root + deployments[env], tree)
            filename = policy.get("manifest", "workload.yaml")
            if not isinstance(filename, str) or not filename:
                raise Rejected(f"{name}: expected a release manifest file")
            manifest = target / filename
            if not manifest.is_relative_to(target) or filename != manifest.relative_to(target).as_posix():
                raise Rejected(f"{name}: expected a relative release manifest filename")
            if manifest.resolve() != manifest or not manifest.is_file():
                raise Rejected(f"{name}: expected a release manifest in {target}")
            for other, folder in deployments.items():
                sibling = repo_path(root + folder, tree)
                if other != env and (target.is_relative_to(sibling) or sibling.is_relative_to(target)):
                    raise Rejected(f"{name}: give the publish target its own deployment directory")
        roots[name] = root
    return roots


def registration_changes(paths, base):
    """Return previous entries for changed registrations and paths handled here."""
    catalog = "delivery/standard/config.json"
    descriptors = {path: path.split("/")[1] for path in paths
                   if re.fullmatch(r"apps/[a-z0-9]+(?:-[a-z0-9]+)*/delivery[.]json", path)}
    # Path-only callers cannot distinguish a new descriptor from an edit.
    previous = dict.fromkeys(descriptors.values())
    handled = set(descriptors)
    if base is None or not (descriptors or catalog in paths):
        return previous, handled

    # An absent file is a new registration. A failed Git read must fail the route.
    existing = set(git("ls-tree", "--name-only", base, "--", catalog, *descriptors).splitlines())
    if catalog in paths:
        before = json.loads(git("show", f"{base}:{catalog}")) if catalog in existing else {}
        after = json.loads(repo_path(catalog).read_text())
        old_apps = before.pop("additional_apps", {})
        new_apps = after.pop("additional_apps", {})
        for name in old_apps.keys() | new_apps.keys():
            if old_apps.get(name) != new_apps.get(name):
                previous[name] = old_apps.get(name)
        # Keep full checks for any change to shared routing or platform settings.
        for value in (before, after):
            value.get("application", {}).pop("merge_policy", None)
        if before == after:
            handled.add(catalog)

    # A registration may move between the catalog and an app file in the same PR.
    for path, name in descriptors.items():
        if path in existing:
            previous[name] = json.loads(git("show", f"{base}:{path}"))
    return previous, handled


def tasks(paths, cfg, roots, shared, previous):
    selected = []
    releases = []
    for name, root in roots.items():
        entry = cfg["additional_apps"][name]
        changed = name in previous
        before = previous.get(name, entry) or {}
        changes = {path for path in paths if path.startswith(root)}
        outside = changes.copy()
        affected = set()
        for env, folder in entry["deployments"].items():
            matching = {p for p in changes if p.startswith(root + folder + "/")}
            outside.difference_update(matching)
            if matching:
                affected.add(env)

        # Deployment-only apps can share Kustomize bases outside the target folders.
        deployment_only = "source_check" not in entry
        if shared or changed or LIMIT_RANGE in paths or (deployment_only and outside):
            affected.update(entry["deployments"])
        selected.extend({"app": name, "environment": env} for env in entry["deployments"] if env in affected)
        if deployment_only:
            continue

        # During a folder move, deleted manifests under the previous path are
        # deployment changes too. Files retained outside the new path count as source.
        source = outside
        if changed and source:
            old_folders = tuple(root + path + "/" for path in before.get("deployments", {}).values())
            source = {path for path in source if not path.startswith(old_folders) or repo_path(path).exists()}

        publish = "publish" in entry
        image_change = bool(source) or not before or (publish and "publish" not in before)
        if publish and image_change:
            releases.append(name)
        if shared or image_change or entry["source_check"] != before.get("source_check"):
            task = {"app": name}
            if image_change and (publish or repo_path(root + "Dockerfile").is_file()):
                task["scan_image"] = True
            selected.append(task)
    return selected, sorted(releases)


def quantity(value):
    # Accept decimal SI, binary SI and exponent notation used by Kubernetes.
    match = re.fullmatch(r"(\+?(?:\d+(?:\.\d*)?|\.\d+))([eE][+-]?\d+|[KMGTPE]i|[numkMGTPE])?", str(value))
    if not match:
        raise Rejected(f"Invalid nonnegative resource quantity: {value}")
    number, suffix = match.groups()
    number = Decimal(number)
    if not suffix:
        return number
    if suffix in ("Ki", "Mi", "Gi", "Ti", "Pi", "Ei"):
        return number * 1024 ** ("KMGTPE".index(suffix[0]) + 1)
    if len(suffix) > 1:
        return number.scaleb(int(suffix[1:]))
    return number.scaleb({"n": -9, "u": -6, "m": -3, "k": 3, "M": 6,
                          "G": 9, "T": 12, "P": 15, "E": 18}[suffix])


def check_deployments(documents, policy):
    deployments = [doc for doc in documents if doc and doc.get("kind") == "Deployment"]
    if not deployments:
        raise Rejected("Expected a Deployment in the rendered Kustomize application")
    minima = [rule["min"] for rule in policy["spec"]["limits"] if rule["type"] == "Container" and "min" in rule]
    for obj in deployments:
        meta = obj["metadata"]
        pod = obj["spec"]["template"]["spec"]
        for container in [*pod.get("initContainers", []), *pod["containers"]]:
            label = f"{meta['name']}/{container['name']}"
            image = container["image"].split("@")
            if len(image) != 2 or not image[0] or not DIGEST.fullmatch(image[1]):
                raise Rejected(f"{label}: expected image pinned by sha256 digest")
            if meta.get("namespace", policy["metadata"]["namespace"]) == policy["metadata"]["namespace"]:
                requests = container.get("resources", {}).get("requests", {})
                for minimum in minima:
                    for key in requests.keys() & minimum.keys():
                        if quantity(requests[key]) < quantity(minimum[key]):
                            raise Rejected(f"{label}: {key} request {requests[key]} below minimum {minimum[key]}")


def check(cfg, name, environment=None, image_tag=None):
    entry = cfg["additional_apps"][name]
    root = repo_path(app_roots(cfg)[name])
    if environment is None:
        if "source_check" not in entry:
            raise Rejected(f"{name}: deployment-only app, use --environment to check a deployment")
        command = entry["source_check"]
        if not image_tag or command != ["docker", "build", "."]:
            run(command, cwd=root)
        if image_tag:
            run(["docker", "build", "--platform", "linux/amd64", "--tag", image_tag, "."], cwd=root)
        return
    folder = root / entry["deployments"][environment]
    render_deployment(folder)


def render_deployment(folder):
    rendered = run(["kubectl", "kustomize", str(folder)], capture_output=True).stdout
    documents = [doc for doc in yaml.load_all(rendered, Loader=UniqueLoader) if doc]
    check_deployments(documents, load_yaml(repo_path(LIMIT_RANGE)))
    return documents
