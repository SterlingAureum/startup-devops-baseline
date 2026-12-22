"""Advisory resource impact for the same catalog and roots as the bindings preview."""
from collections import defaultdict
from html import escape

from binding_impact import INPUT_ERRORS, compare_bindings
from common import ROOT
from render_diff import preview_parent, render_objects, resource_changes


def target(key):
    env, profile, app = key
    return {"environment": env, "profile": profile, "app": app}


def render_side(records, tree, side, issues):
    rendered = {}
    owners = defaultdict(list)
    for key, value in sorted(records.items()):
        if value is None:
            rendered[key] = None
            continue
        _, child = value
        try:
            renderer, objects = render_objects(child, tree)
        except INPUT_ERRORS:
            issues.append({**target(key), "side": side, "reason": "resource_render_unknown"})
            rendered[key] = None
            continue
        rendered[key] = renderer, objects
        for identity in objects:
            # Alternative profiles are not necessarily the same cluster.
            owners[key[:2], identity].append(key)
    for (_, identity), keys in owners.items():
        if len(keys) > 1:
            for key in keys:
                issues.append({**target(key), "side": side, "reason": "resource_conflict",
                               "kind": identity[1], "name": identity[3]})
                rendered[key] = None
    return rendered


def recommend(changes, binding):
    if changes is None:
        return ["resolve_unknown_inputs", "check_live_state"]
    checks = set()
    if changes or binding:
        checks.add("verify_target")
    if {"unregistered_still_bound", "application_changed", "application_namespace_changed",
            "root_changed", "detached", "namespace_changed"} & set(binding):
        checks.add("review_ownership")
    if {"project_changed", "root_project_changed", "repository_changed"} & set(binding):
        checks.add("review_access")
    if {"detached", "finalizers_changed", "prune_changed", "root_prune_changed"} & set(binding):
        checks.add("review_retention")
    if "path_changed" in binding:
        checks.add("check_release_paths")
    for row in changes:
        if row["change"] == "removed":
            checks.add("review_retention")
        if row["kind"] in {"Service", "Ingress", "NetworkPolicy"}:
            checks.add("verify_traffic")
        if row["kind"] in {"Secret", "ExternalSecret", "ServiceAccount"} or row["group"] == "rbac.authorization.k8s.io":
            checks.add("review_access")
        for field in row.get("fields", []):
            if field["path"].endswith(".image"):
                checks.add("verify_image")
            if field["path"] == "spec.replicas":
                checks.add("verify_capacity")
            if field["path"] == "spec.minReadySeconds":
                checks.add("verify_readiness")
    return sorted(checks)


def resource_impact(base, current=ROOT, *, plan=None):
    base, current = base.resolve(), current.resolve()
    report, inputs = compare_bindings(base, current, render=preview_parent)
    report.update(scope="resources", planned=plan, resources=None)
    if inputs is None:
        return report
    before, after, failed = inputs
    old = render_side(before, base, "base", report["issues"])
    new = render_side(after, current, "current", report["issues"])
    bindings = {(r["environment"], r["profile"], r["app"]): r["changes"]
                for r in report["bindings"] or []}
    targets = []
    changed = 0
    for key in sorted(old.keys() | new.keys()):
        row = target(key)
        prior = old.get(key, (None, {}))
        proposed = new.get(key, (None, {}))
        binding = bindings.get(key, [])
        if prior is None or proposed is None or (key[0] in failed and (key not in old or key not in new)):
            changes = None
        else:
            changes = resource_changes(prior[1], proposed[1])
            if not changes and not binding:
                continue
            changed += bool(changes)
            row.update(renderer=proposed[0] or prior[0], before_count=len(prior[1]), after_count=len(proposed[1]))
        record = after.get(key) or before.get(key)
        if record:
            row.update(application=record[0]["application"], revision=record[0]["revision"])
        # A push target selects only the standard application. Additional app
        # deployment checks never imply runtime verification of that app.
        runtime = None if plan is None else (key[2] == plan["standard_app"] and key[0] in plan["runtime_targets"])
        row.update(changes=changes, binding_changes=binding, recommended=recommend(changes, binding),
                   runtime_selected=runtime)
        targets.append(row)
    if report["issues"]:
        report["status"] = "unknown"
    report["resources"] = {"changed_targets": changed if not report["issues"] else None, "targets": targets}
    return report


def code(value):
    return "<code>" + escape(" ".join(str(value).splitlines())).replace("|", "&#124;") + "</code>"


def write_summary(report, stream):
    """Only render public labels, locations and predefined diagnostics."""
    print("### Application resource preview\n", file=stream)
    if report["issues"]:
        print("**Incomplete comparison.** Review the affected inputs and live state.\n", file=stream)
        for issue in report["issues"][:20]:
            print("-", code(" / ".join(issue[k] for k in ("side", "environment", "profile", "app", "reason")
                                       if k in issue)), file=stream)
    else:
        print("Targets with resource changes", report["resources"]["changed_targets"], file=stream)
    plan = report["planned"]
    if plan is None:
        print("\nCI selection unavailable.", file=stream)
    else:
        checks = [key for key in ("tests", "bindings", "platform", "iac") if plan.get(key)]
        print("\nSelected checks", code(", ".join(checks) or "none"), file=stream)
        print("\nStandard render checks", code(", ".join(plan["environments"]) or "none"), file=stream)
        apps = [task["app"] + "/" + task.get("environment", "source") for task in plan["additional_tasks"]]
        print("\nAdditional checks", code(", ".join(apps) or "none"), file=stream)
        images = ([plan["standard_app"]] if plan.get("application") else []) + plan.get("publish_apps", [])
        print("\nImage publication candidates", code(", ".join(images) or "none"), file=stream)
        print("\nStandard push runtime candidates", code(", ".join(plan["runtime_targets"]) or "none"), file=stream)
    for registration in report["registrations"] or []:
        print("\nRegistration", code(registration["app"]), code(registration["change"]), file=stream)
    rows = (report["resources"] or {}).get("targets", [])
    if rows:
        print("\n| App and profile | Binding and resources | Recommended checks | Push runtime candidate |",
              "| --- | --- | --- | --- |", sep="\n", file=stream)
    for row in rows[:50]:
        details = list(row["binding_changes"])
        if row["changes"] is None:
            details.append("unknown")
        elif not row["changes"]:
            details.append("resources unchanged")
        else:
            for obj in row["changes"][:10]:
                fields = " ".join(f["path"] for f in obj.get("fields", [])[:5])
                details.append(f"{obj['change']} {obj['kind']}/{obj['name']} {fields}".strip())
        selected = {True: "yes", False: "no", None: "unknown"}[row["runtime_selected"]]
        print("|", code(row["app"] + " / " + row["environment"] + " / " + row["profile"]), "|", "<br>".join(map(code, details)),
              "|", code(", ".join(row["recommended"])), "|", selected, "|", file=stream)
    print("\nAdvisory only. The step log contains the JSON report. No cluster reads or job scheduling.",
          file=stream)
