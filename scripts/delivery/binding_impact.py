"""Compare delivery registrations and rendered Argo CD declarations in two local trees."""
from pathlib import Path
import subprocess

import yaml

from additional_apps import app_roots
from app_bindings import candidate_apps, resolve_bindings
from binding_report import parent_specs
from common import DEFAULT_CONFIG, ROOT, Rejected, config, repo_path
from gitops import render_parent, source, standard_child


# Do not print renderer stderr, raw configuration or exception text in a review.
INPUT_ERRORS = (Rejected, OSError, ValueError, TypeError, KeyError, AttributeError,
                subprocess.CalledProcessError, yaml.YAMLError)


def registration_changes(before, after):
    rows = []
    for app in sorted(before.keys() | after.keys()):
        old, new = before.get(app), after.get(app)
        if old == new:
            continue
        change = "registered" if old is None else "unregistered" if new is None else "updated"
        old, new = old or {}, new or {}
        fields = sorted(k for k in ("deployments", "namespace", "required_profiles", "source_check", "publish")
                        if old.get(k) != new.get(k))
        rows.append({"app": app, "change": change, "fields": fields,
                     "previous_required_profiles": sorted(old.get("required_profiles", [])),
                     "required_profiles": sorted(new.get("required_profiles", []))})
    return rows


def prune(app):
    automated = (app["spec"].get("syncPolicy") or {}).get("automated") or {}
    return automated.get("enabled") is not False and automated.get("prune") is True


def declaration(root, child, tree):
    src = source(child)
    path = src["path"]
    folder = repo_path(path, tree)
    if not folder.is_dir() or folder.resolve() != folder or folder.relative_to(tree).as_posix() != path:
        raise Rejected("Invalid child source directory")
    spec, meta = child["spec"], child["metadata"]
    return {"root": root["metadata"]["name"], "root_prune": prune(root),
            "root_project": root["spec"].get("project", "default"), "application": meta["name"],
            "application_namespace": meta.get("namespace", root["spec"]["destination"]["namespace"]),
            "project": spec.get("project", "default"), "namespace": spec["destination"]["namespace"],
            "path": path, "revision": src["targetRevision"], "prune": prune(child),
            "finalizers": sorted(meta.get("finalizers") or [])}


def additional_id(child, env, names):
    candidates = set()
    spec = child["spec"]
    for src in [spec.get("source") or {}, *spec.get("sources", [])]:
        path = src.get("path") or ""
        candidates.update(candidate_apps(names, env, child["metadata"]["name"], path))
        # A Root can declare an app even when neither tree has a descriptor.
        parts = Path(path).parts
        if len(parts) >= 2 and parts[0] == "apps":
            candidates.add(parts[1])
    if len(candidates) > 1:
        raise Rejected("Ambiguous application identity")
    return next(iter(candidates), None)


def profile_bindings(cfg, env, root, children, tree, names, context, issues):
    """Validate each observed child separately so a missing binding stays visible."""
    profile = root["spec"]["source"]["path"]
    records = {}
    standard = standard_child(cfg, env, root, children)
    for child in children:
        if child is standard:
            app = cfg["application"]["release_name"]
            registered = required = True
        else:
            app = additional_id(child, env, names)
            if app is None:
                continue
            entry = cfg["additional_apps"].get(app)
            registered = entry is not None
            required = registered and profile in entry.get("required_profiles", [])
        try:
            if app in records:
                raise Rejected("Duplicate application binding")
            if registered and child is not standard:
                resolve_bindings(dict(cfg, additional_apps={app: entry}), env, root, [child], tree)
            record = declaration(root, child, tree)
            record.update(registered=registered, required=required)
            # Keep render inputs private. Only the declaration enters the report.
            records[app] = (record, child)
        except INPUT_ERRORS:
            issues.append({**context, "app": app, "reason": "invalid_binding"})
            records[app] = None
    return records


def inventory(cfg, tree, names, side, issues, render):
    records, profiles, failed = {}, set(), set()
    try:
        specs = list(parent_specs(cfg))
    except INPUT_ERRORS:
        issues.append({"side": side, "reason": "invalid_root_catalog"})
        return None, failed
    for env, manifest, transition, _ in specs:
        context = {"side": side, "environment": env, "manifest": manifest}
        try:
            root, children = render(cfg, env, manifest, tree=tree, transition=transition)
            profile = root["spec"]["source"]["path"]
            context["profile"] = profile
            if (env, profile) in profiles:
                raise Rejected("Duplicate profile")
            profiles.add((env, profile))
            observed = profile_bindings(cfg, env, root, children, tree, names, context, issues)
        except INPUT_ERRORS:
            issues.append({**context, "reason": "invalid_binding" if "profile" in context else "root_render_failed"})
            failed.add(env)
            continue
        for app, value in observed.items():
            records[env, profile, app] = value
    for app, entry in sorted(cfg["additional_apps"].items()):
        for profile in sorted(set(entry.get("required_profiles", []))):
            if not any(p == profile for _, p in profiles):
                issues.append({"side": side, "app": app, "profile": profile, "reason": "unknown_required_profile"})
            elif not any(p == profile and name == app for _, p, name in records):
                issues.append({"side": side, "app": app, "profile": profile, "reason": "missing_required_binding"})
    return records, failed


def binding_changes(before, after, failed):
    rows = []
    remaining = {app for _, _, app in after}
    for key in sorted(before.keys() | after.keys()):
        env, profile, app = key
        if (key in before and before[key] is None) or (key in after and after[key] is None):
            continue
        old, old_child = before.get(key, (None, None))
        new, new_child = after.get(key, (None, None))
        if env in failed and (old is None or new is None):
            # An unreadable profile could hide the other half of a move.
            continue
        if old is None:
            changes = ["attached"]
        elif new is None:
            changes = ["detached"]
            if not failed and app not in remaining:
                changes.append("last_binding_removed")
        else:
            changes = [field + "_changed" for field in old if old[field] != new[field]]
            if old_child["spec"]["source"]["repoURL"] != new_child["spec"]["source"]["repoURL"]:
                changes.append("repository_changed")
            if old["registered"] and not new["registered"]:
                changes.remove("registered_changed")
                changes.insert(0, "unregistered_still_bound")
        if changes:
            rows.append({"environment": env, "profile": profile, "app": app, "changes": changes,
                         "before": old, "after": new})
    return rows


def compare_bindings(base, current, *, render=None):
    render = render or render_parent
    report = {"schema_version": 1, "mode": "offline", "scope": "bindings",
              "status": "unknown", "registrations": None, "bindings": None, "issues": []}
    issues = report["issues"]
    configs = {}
    for side, tree in (("base", base), ("current", current)):
        try:
            tree = tree.resolve()
            cfg = config(repo_path(DEFAULT_CONFIG.relative_to(ROOT).as_posix(), tree), tree=tree)
            app_roots(cfg, tree=tree)
            configs[side] = (cfg, tree)
        except INPUT_ERRORS:
            issues.append({"side": side, "reason": "invalid_catalog_or_registration"})
    if issues:
        return report, None
    old = configs["base"][0]["additional_apps"]
    new = configs["current"][0]["additional_apps"]
    report["registrations"] = registration_changes(old, new)
    names = old.keys() | new.keys()
    before, failed_base = inventory(*configs["base"], names, "base", issues, render)
    after, failed_current = inventory(*configs["current"], names, "current", issues, render)
    if before is None or after is None:
        return report, None
    changes = binding_changes(before, after, failed_base | failed_current)
    report["bindings"] = None if issues and not changes else changes
    if not issues:
        report["status"] = "complete"
    return report, (before, after, failed_base | failed_current)


def binding_impact(base, current=ROOT):
    return compare_bindings(base, current)[0]
