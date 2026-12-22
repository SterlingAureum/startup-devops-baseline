"""Check registered app directories against the Applications a root actually renders."""
from pathlib import Path

from common import Rejected, repo_path


def check_field(label, field, expected, observed):
    if expected != observed:
        raise Rejected(f"{label}: expected {field} {expected!r}, got {observed!r}")


def candidate_apps(names, environment, name, path):
    parts = Path(path).parts
    candidates = {name, name.removesuffix("-" + environment)} & names
    if len(parts) >= 2 and parts[0] == "apps" and parts[1] in names:
        candidates.add(parts[1])
    return candidates


def resolve_bindings(cfg, environment, root, children, tree):
    """Match by directory or conventional child name. An app can be staged before attachment."""
    entries = cfg.get("additional_apps", {})
    if not entries:
        return {}
    parent = root["spec"]["source"]
    profile = parent["path"]
    found = {}
    for child in children:
        meta = child["metadata"]
        name = meta["name"]
        spec = child["spec"]
        src = spec.get("source") or {}
        path = src.get("path") or ""
        candidates = candidate_apps(entries.keys(), environment, name, path)
        if not candidates:
            continue
        label = f"{profile} Application/{name}"
        if len(candidates) != 1:
            raise Rejected(f"{label}: ambiguous registered applications {sorted(candidates)}")
        app = candidates.pop()
        label += f" ({app})"
        if app in found:
            raise Rejected(f"{label}: duplicate binding, already attached by {found[app]['application']}")
        entry = entries[app]
        folders = {target: f"apps/{app}/{folder}" for target, folder in entry["deployments"].items()}
        if environment in folders:
            check_field(label, "path", folders[environment], path)
        elif path not in folders.values():
            raise Rejected(f"{label}: expected a registered path in {sorted(folders.values())}, got {path!r}")
        folder = repo_path(path, tree)
        if not folder.is_dir() or folder.resolve() != folder or path != folder.relative_to(tree).as_posix():
            raise Rejected(f"{label}: missing or invalid deployment directory {path!r}")
        if "sources" in spec or set(src) - {"repoURL", "targetRevision", "path"}:
            raise Rejected(f"{label}: expected one plain Kustomize source without overrides")
        check_field(label, "apiVersion", "argoproj.io/v1alpha1", child.get("apiVersion"))
        namespace = root["spec"]["destination"]["namespace"]
        check_field(label, "Application namespace", namespace, meta.get("namespace", namespace))
        if src.get("repoURL") != parent["repoURL"]:
            raise Rejected(f"{label}: repoURL differs from the GitOps root")
        check_field(label, "targetRevision", parent["targetRevision"], src.get("targetRevision"))
        destination = spec["destination"]
        if "name" in destination:
            raise Rejected(f"{label}: select the in-cluster server only")
        check_field(label, "server", "https://kubernetes.default.svc", destination.get("server"))
        check_field(label, "namespace", entry.get("namespace", cfg["application"]["namespace"]),
                    destination.get("namespace"))
        found[app] = {"application": name, "path": path, "namespace": destination["namespace"],
                      "targets": sorted(target for target, folder in folders.items() if folder == path)}
    for app, entry in entries.items():
        if profile in entry.get("required_profiles", []) and app not in found:
            raise Rejected(f"{profile}: missing required GitOps binding for {app}")
    return found
