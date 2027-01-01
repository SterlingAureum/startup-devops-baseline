"""Only installed facts enter these checks. No implicit approvals or defaults."""
import re

from ..contracts.io import digest
from .result import reject_if, require

IMAGE = re.compile(r"([a-z0-9][a-z0-9._:/-]*)@(sha256:[0-9a-f]{64})")


def authorize(request, policy):
    require(policy and policy.get("revision") and policy.get("principal"), "authorization_unconfirmed")
    for key, field in (("actions", "action"), ("instances", "instance_id")):
        require(isinstance(policy.get(key), list), "authorization_unconfirmed")
        reject_if(request[field] not in policy[key], "action_not_authorized")
    require(policy.get("stage") == "dev", "unsupported_in_i1")
    reviews = policy.get("required_reviews")
    require(type(reviews) is int and reviews >= 0, "policy_unconfirmed")


def check_state(state, entry, commit):
    require(state, "installation_unconfirmed")
    reject_if(state.get("occupied") is True, "instance_occupied")
    require(state.get("occupied") is False and state.get("synced_commit") == commit,
            "baseline_unconfirmed")
    require(state.get("cluster") == entry.cluster and state.get("namespace") == entry.namespace
            and state.get("app") == entry.app and state.get("path") == entry.path,
            "installation_unconfirmed")


def desired_image(request, entry, source, declaration, build):
    require(build and build.get("verified") is True, "source_not_proven")
    expected = {"app_id": entry.app, "source_commit": source.commit,
                "repository": source.name, "build_id": request["selection"]["build_id"]}
    require(all(build.get(k) for k in expected), "source_not_proven")
    reject_if(declaration.get("app_id") != entry.app or any(build[k] != v for k, v in expected.items()),
              "source_mismatch")
    image = build.get("image", "")
    require(IMAGE.fullmatch(image) and len(image) <= 200, "source_not_proven")
    return image


def desired_capacity(request, state):
    targets = state.get("capacity_targets")
    require(isinstance(targets, list) and type(state.get("hpa")) is bool, "capacity_unconfirmed")
    reject_if(len(targets) != 1 or state["hpa"], "capacity_not_owned")
    low, high = state.get("minimum"), state.get("maximum")
    require(type(low) is int and type(high) is int and 0 <= low <= high, "capacity_unconfirmed")
    replicas = request["selection"]["replicas"]
    reject_if(not low <= replicas <= high, "capacity_out_of_range")
    return replicas


def summarize(request, entry, facts, target, changes, tools, policy, records):
    """Bind source selection, effective object identities and all observed inputs."""
    allowed = [entry.instance]
    affected = allowed if changes else []
    shown = []
    for change in changes:
        item = {k: change[k] for k in ("field", "before", "after")}
        if item not in shown:
            shown.append(item)
    return dict(app_id=entry.app, instance_id=entry.instance, action=request["action"],
                selection_digest=digest(request["selection"]), target=target,
                scope=dict(possible=[entry.root], affected=affected, allowed=allowed,
                           verify_after_merge=affected),
                changes=shown, release=None, qualification_digest=None,
                required_reviews=policy["required_reviews"], policy_digest=digest(policy),
                input_digest=digest([records, facts]), tool_digest=digest(tools),
                change_digest=digest(changes))
