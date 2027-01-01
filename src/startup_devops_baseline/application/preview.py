"""Use temporary trees exclusively. The application layer has no publisher."""
from pathlib import Path
from tempfile import TemporaryDirectory

from ..adapters.git_read import checkout
from ..adapters.layout import dev_entries, legacy_inventory, legacy_limits, render_dev
from ..contracts.io import Invalid, validate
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
                legacy_limits(context, request, target, notes)
            raise Stop("installation_unconfirmed")
    except Stop as stop:
        result.update(decision=stop.decision, reasons=[stop.reason])
    except (Invalid, KeyError, IndexError, TypeError, ValueError, RecursionError):
        result.update(decision="unknown", reasons=["facts_unresolved"])
    return validate("plan", result), notes
