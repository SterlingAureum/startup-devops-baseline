"""Ownership is keyed by the destination, not the Application label."""
from dataclasses import dataclass
import re

from .result import reject_if, require


@dataclass(frozen=True)
class Entry:
    instance: str
    app: str
    cluster: str
    namespace: str
    root: str
    path: str
    ref: str
    engine: str

    def describe(self, objects):
        return {**vars(self), "objects": sorted("/".join(key) for key in objects)}


# In the limited dev layout these resources all have namespaced scope.
NAMESPACED = {("apps", "Deployment"), ("", "Service"), ("", "ConfigMap"),
              ("autoscaling", "HorizontalPodAutoscaler")}


def index(entry, documents, *, legacy=False):
    result = {}
    for obj in documents:
        group = obj["apiVersion"].rpartition("/")[0]
        kind, meta = obj["kind"], obj["metadata"]
        name = meta["name"]
        ns = meta.get("namespace", entry.namespace)
        require(all(isinstance(part, str) and re.fullmatch(r"[A-Za-z0-9_.-]+", part)
                    for part in (ns, name, kind, group or "core")), "render_unresolved")
        if not legacy:
            require((group, kind) in NAMESPACED, "resource_scope_unknown")
            reject_if(ns != entry.namespace, "scope_exceeded")
        key = (entry.cluster, ns, group or "core", kind, name)
        reject_if(key in result, "multiple_owners")
        result[key] = obj
    return result


def check_owners(groups):
    seen = set()
    for resources in groups:
        reject_if(seen.intersection(resources), "multiple_owners")
        seen.update(resources)
