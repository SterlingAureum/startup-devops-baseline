"""Use temporary trees exclusively. The application layer has no publisher."""
from pathlib import Path
from tempfile import TemporaryDirectory

from ..adapters.candidate import prepare
from ..adapters.git_read import checkout, label
from ..adapters.layout import dev_entries, legacy_inventory, legacy_limits, render_dev
from ..adapters.render import versions
from ..contracts.io import Invalid, digest, read_object, validate
from ..core.changes import effective_changes
from ..core.decision import authorize, check_state, desired_capacity, desired_image, summarize
from ..core.result import Stop, require


def _snapshots(context, area, roles):
    repos = context["repos"]
    legacy = context["layout"] == "legacy"
    require(legacy or context["layout"] == "dev", "layout_unresolved")
    result = {}
    for role in roles:
        require(role in repos, "snapshot_unavailable")
        result[role] = checkout(role, repos[role], area, legacy=legacy,
                                observe=legacy and "commit" not in repos[role])
    return result


def inspect(context, app=None):
    with TemporaryDirectory() as temp:
        if context["layout"] == "legacy":
            snaps = _snapshots(context, Path(temp), ["target"])
            rows, excluded, missing = legacy_inventory(snaps["target"].root, app)
            entries = [entry.describe(objects) for entry, objects in rows]
            installation = "unconfirmed"
            installed = context.get("legacy", {}).get("installed")
            if isinstance(installed, list):
                installation = "declared in local context"
                for item in entries:
                    item["installations"] = [
                        dict(cluster=label(row["cluster"]), instance=label(row["instance"]),
                             tracking=row["tracks"], matches_snapshot=row["commit"] == snaps["target"].commit)
                        for row in installed if row["root"] == item["root"] and type(row["tracks"]) is bool
                    ]
        else:
            snaps = _snapshots(context, Path(temp), ["installation", "target", "control"])
            targets = dev_entries(snaps)
            objects = render_dev(snaps["target"].root, targets)
            entries = [entry.describe(objects[key]) for key, entry in targets.items()
                       if app is None or entry.app == app]
            installation = "declared in local context"
            excluded, missing = [], []
        return dict(entries=entries, excluded=excluded, missing=missing, installation=installation,
                    snapshots=[snap.record() for snap in snaps.values()])


def plan(context, request):
    """Plan from an installed fact provider. Never accept facts in the request."""
    validate("request", request)
    notes, records = [], []
    result = dict(schema_version="delivery-plan/v1", request_id=request["request_id"],
                  summary=None, review_digest=None, snapshots=records)
    try:
        require(request["action"] in {"deliver", "scale"}, "unsupported_in_i1")
        with TemporaryDirectory() as temp:
            if context["layout"] == "legacy":
                target = _snapshots(context, Path(temp), ["target"])["target"]
                records.append(target.record())
                legacy_limits(context, request, target, notes, records)
            summary = _dev(context, request, Path(temp), records, notes)
            if summary["changes"]:
                result.update(decision="ready", summary=summary, reasons=[], review_digest=digest(summary))
            else:
                notes.append("No write needed. Runtime acceptance remains independent.")
                result.update(decision="noop", summary=summary, reasons=["already_desired"])
    except Stop as stop:
        result.update(decision=stop.decision, reasons=[stop.reason])
    except (Invalid, KeyError, IndexError, TypeError, ValueError, RecursionError):
        result.update(decision="unknown", reasons=["facts_unresolved"])
    return validate("plan", result), notes


def _stable(tree, entries):
    def get_digest(data):
        return digest([data[k] for k in sorted(data)])

    first = render_dev(tree, entries)
    repeated = render_dev(tree, entries)
    require(first.keys() == repeated.keys() and all(get_digest(first[k]) == get_digest(repeated[k])
            for k in first), "render_unresolved")
    return first


def _dev(context, request, area, records, notes):
    policy = context.get("policy")
    authorize(request, policy)
    delivery = request["action"] == "deliver"
    roles = ["installation"] + (["source"] if delivery else []) + ["target", "control"]
    snaps = _snapshots(context, area, roles)
    records.extend(snap.record() for snap in snaps.values())
    target = snaps["target"]
    require(target.ref == policy.get("dev_branch"), "baseline_unconfirmed")
    entries = dev_entries(snaps)
    instance = request["instance_id"]
    require(instance in entries, "instance_not_attached", "blocked")
    entry = entries[instance]
    notes.append(f"Selected    {entry.cluster}/{entry.namespace}  {entry.engine}")
    notes.append(f"Authorized  {request['action']}  {entry.instance}")
    state = context.get("state", {}).get(instance)
    check_state(state, entry, target.commit)
    build = None
    if delivery:
        build = context.get("builds", {}).get(request["selection"]["build_id"])
        source = snaps["source"]
        value = desired_image(request, entry, source, read_object(source.root / "delivery.json"), build)
    else:
        value = desired_capacity(request, state)

    candidate, edit, written = prepare(context, area, target, entries, entry, state, value, records)
    before = _stable(target.root, entries)
    after = _stable(candidate, entries) if written else before
    changes = effective_changes(entry, state, before, after, value, written)
    tools = versions(area, {e.engine for e in entries.values()})
    require(isinstance(context.get("tool_revision"), str) and context["tool_revision"], "tool_unconfirmed")
    tools["sdb"] = context["tool_revision"]
    for other in sorted(set(entries) - {instance}):
        if other in policy["instances"]:
            notes.append(f"Unchanged   {other}")
    notes.append(f"Field       {'.'.join(map(str, edit.keys))}")
    for change in changes:
        notes.append(f"Object      {change['object']}  {change['container'] or change['field']}")
    destination = dict(role="dev", repository=target.name, branch=target.ref, path=edit.path)
    facts = dict(state=state, build=build, bound_field=edit.keys, entry=vars(entry))
    return summarize(request, entry, facts, destination, changes, tools, policy, records)
