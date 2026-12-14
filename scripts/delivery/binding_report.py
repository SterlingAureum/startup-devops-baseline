"""Offline delivery inventory for the checked tree and, optionally, a PR base."""
from html import escape
import json
import os
from pathlib import Path

import additional_apps
from app_bindings import check_field, resolve_bindings
from common import ROOT, Rejected, application_entries, repo_path
from gitops import render_parent


def parent_specs(cfg):
    """Yield the catalog root manifest, optional transition path and database mode."""
    for target, env in cfg["environments"].items():
        yield target, env["root_manifest"], None, None
        for mode, manifest in env.get("database_profiles", {}).items():
            yield target, manifest, None, mode
        if env.get("personal_http_root"):
            yield target, env["personal_http_root"], None, "none"
        # The CLI switches the overlay source during database preparation.
        for folder in env["cluster_paths"]:
            if folder.rstrip("/").endswith("-prepare-database"):
                yield target, env["root_manifest"], folder.rstrip("/"), "none"


def parents(cfg, tree=None):
    for target, manifest, transition, _ in parent_specs(cfg):
        yield target, *render_parent(cfg, target, manifest, tree=tree, transition=transition)


def previous_bindings(tree):
    """Read only the base declarations. A PR may be repairing invalid old bindings."""
    catalog = repo_path("delivery/standard/config.json", tree)
    if not catalog.is_file():
        return set()
    cfg = json.loads(catalog.read_text())
    entries = application_entries(cfg, catalog, tree)
    folders = {f"apps/{app}/{folder}": app for app, entry in entries.items()
               for folder in entry["deployments"].values()}
    before = set()
    if folders:
        for target, root, children in parents(cfg, tree):
            for child in children:
                path = (child["spec"].get("source") or {}).get("path")
                if path in folders:
                    before.add((target, root["spec"]["source"]["path"], folders[path],
                                child["metadata"]["name"], path))
    return before


def deployment_images(path, namespace):
    documents = additional_apps.render_deployment(repo_path(path))
    images = []
    for doc in documents:
        if doc["kind"] == "Deployment":
            check_field(path, "Deployment namespace", namespace, doc["metadata"].get("namespace", namespace))
            images.extend(c["image"] for c in doc["spec"]["template"]["spec"]["containers"])
    return sorted(set(images))


def cell(value):
    text = escape(" ".join(value.splitlines())).replace("|", "&#124;")
    return f"<code>{text}</code>"


def write_summary(stream, registrations, removed, path_changes):
    print("### Additional app bindings\n", file=stream)
    if path_changes:
        print("**Changed GitOps source paths. Review the rendered resources and pruning.**\n", file=stream)
        print("| App | Consumer | Profile | Application | Previous directory | New directory |", file=stream)
        print("| --- | --- | --- | --- | --- | --- |", file=stream)
        for row in path_changes:
            fields = [row[key] for key in ("app", "consumer", "profile", "application", "previous_path", "path")]
            print("| " + " | ".join(map(cell, fields)) + " |", file=stream)
        print(file=stream)
    if removed:
        print("**Review removed GitOps bindings and Argo CD pruning.**\n", file=stream)
        print("| App | Consumer | Profile | Application | Deployment directory |", file=stream)
        print("| --- | --- | --- | --- | --- |", file=stream)
        for row in removed:
            fields = [row[key] for key in ("app", "consumer", "profile", "application", "path")]
            print("| " + " | ".join(map(cell, fields)) + " |", file=stream)
        print(file=stream)
    if registrations:
        print("| App | Registered target | Deployment directory | Publish file | Consumer profiles |", file=stream)
        print("| --- | --- | --- | --- | --- |", file=stream)
        for row in registrations:
            path = row["path"]
            manifest = row["publish_manifest"]
            filename = cell(manifest.removeprefix(path + "/")) if manifest else "Not configured"
            consumers = "<br>".join(map(cell, row["consumers"])) or "None"
            print(f"| {cell(row['app'])} | {cell(row['target'])} | {cell(path)} | {filename} | {consumers} |",
                  file=stream)


def report_bindings(cfg, base_dir=None):
    additional_apps.app_roots(cfg)
    entries = cfg["additional_apps"]
    rows = []
    active = {}
    profiles = set()
    standard = {}
    images = {}
    for target, root, children in parents(cfg):
        source = root["spec"]["source"]
        profile = source["path"]
        profiles.add(profile)
        env = cfg["environments"][target]
        if target not in standard:
            standard[target] = {"application": env["application"], "release": env["release"], "profiles": []}
        standard[target]["profiles"].append(profile)
        matches = resolve_bindings(cfg, target, root, children, ROOT)
        for app, match in matches.items():
            path = match["path"]
            key = (path, match["namespace"])
            if key not in images:
                images[key] = deployment_images(*key)
            active[target, profile, app, match["application"]] = path
            rows.append({"app": app, "consumer": target, "profile": profile, **match,
                         "revision": source["targetRevision"], "images": images[key]})

    registrations = []
    for app, entry in sorted(entries.items()):
        unknown = set(entry.get("required_profiles", [])) - profiles
        if unknown:
            raise Rejected(f"{app}: unknown required profiles {sorted(unknown)}")
        for target, folder in entry["deployments"].items():
            path = f"apps/{app}/{folder}"
            consumers = [row["profile"] for row in rows if row["path"] == path]
            publish = entry.get("publish", {})
            manifest = None
            if publish.get("environment") == target:
                manifest = path + "/" + publish.get("manifest", "workload.yaml")
            registrations.append({"app": app, "target": target, "path": path, "publish_manifest": manifest,
                                  "consumers": consumers})
    before = previous_bindings(base_dir.resolve()) if base_dir else set()
    removed, path_changes = [], []
    for target, profile, app, name, path in sorted(before):
        current = active.get((target, profile, app, name))
        row = {"consumer": target, "profile": profile, "app": app, "application": name}
        if current is None:
            removed.append({**row, "path": path})
        elif current != path:
            path_changes.append({**row, "previous_path": path, "path": current})
    report = {"standard": standard, "registrations": registrations, "bindings": rows,
              "removed": removed, "path_changes": path_changes}
    print(json.dumps(report, indent=2))
    if (removed or registrations) and os.getenv("GITHUB_STEP_SUMMARY"):
        with Path(os.environ["GITHUB_STEP_SUMMARY"]).open("a") as stream:
            write_summary(stream, registrations, removed, path_changes)
    return report
