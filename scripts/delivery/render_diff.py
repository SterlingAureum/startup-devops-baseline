"""Offline rendering and value-free comparisons for supported Kubernetes objects."""
import json
from pathlib import Path

import yaml

from common import Rejected, UniqueLoader, load_yaml, repo_path, run
from gitops import render_chart, render_parent, source


# Scope cannot be inferred from the presence or absence of metadata.namespace.
NAMESPACED = {
    "": {"Service", "ServiceAccount", "ConfigMap", "Secret", "PersistentVolumeClaim", "Pod",
         "ResourceQuota", "LimitRange"},
    "apps": {"Deployment", "StatefulSet", "DaemonSet", "ReplicaSet"},
    "batch": {"CronJob", "Job"},
    "autoscaling": {"HorizontalPodAutoscaler"},
    "networking.k8s.io": {"Ingress", "NetworkPolicy"},
    "policy": {"PodDisruptionBudget"},
    "rbac.authorization.k8s.io": {"Role", "RoleBinding"},
    "argoproj.io": {"Rollout", "AnalysisTemplate"},
    "monitoring.coreos.com": {"ServiceMonitor", "PodMonitor", "PrometheusRule"},
    "external-secrets.io": {"ExternalSecret", "SecretStore"},
}
CLUSTER = {
    "": {"Namespace", "PersistentVolume"},
    "rbac.authorization.k8s.io": {"ClusterRole", "ClusterRoleBinding"},
    "storage.k8s.io": {"StorageClass"},
    "argoproj.io": {"ClusterAnalysisTemplate"},
}


def local_kustomization(folder, tree, seen):
    """Check the directory graph before invoking kubectl, which can fetch Git bases."""
    folder = folder.resolve()
    if folder in seen:
        return
    seen.add(folder)
    files = [folder / f for f in ("kustomization.yaml", "kustomization.yml", "Kustomization")
             if (folder / f).is_file()]
    if len(files) != 1 or files[0].is_symlink():
        raise Rejected("Expected one local kustomization")
    doc = load_yaml(files[0])
    if set(doc) & {"helmCharts", "helmChartInflationGenerator", "generators", "transformers", "validators"}:
        raise Rejected("Unsupported Kustomize extension")
    for field in ("resources", "components", "bases"):
        for ref in doc.get(field, []):
            if not isinstance(ref, str) or ":" in ref or "//" in ref or "?" in ref or Path(ref).is_absolute():
                raise Rejected("Expected a local resource reference")
            target = (folder / ref).resolve()
            if not target.is_relative_to(tree) or not target.exists():
                raise Rejected("Missing or external resource")
            if target.is_dir():
                local_kustomization(target, tree, seen)


def preview_parent(cfg, env, manifest, *, tree, transition):
    if env != "local":
        path = transition or source(load_yaml(repo_path(manifest, tree)))["path"]
        local_kustomization(repo_path(path, tree), tree, set())
    root, children = render_parent(cfg, env, manifest, tree=tree, transition=transition)
    parent = source(root)
    for child in children:
        src = child["spec"].get("source") or {}
        if str(src.get("path", "")).startswith("apps/") and any(
                src.get(field) != parent[field] for field in ("repoURL", "targetRevision")):
            raise Rejected("Cannot render an external application from this tree")
    return root, children


def identity(doc, default_namespace):
    api = doc["apiVersion"]
    group, _, version = api.rpartition("/")
    kind, meta = doc["kind"], doc["metadata"]
    if not version or not isinstance(meta["name"], str) or not meta["name"]:
        raise Rejected("Missing object identity")
    if kind in NAMESPACED.get(group, ()):
        namespace = meta.get("namespace") or default_namespace
        if not isinstance(namespace, str) or not namespace:
            raise Rejected("Missing namespace")
        meta["namespace"] = namespace
    elif kind in CLUSTER.get(group, ()) and not meta.get("namespace"):
        namespace = None
    else:
        raise Rejected("Unknown or inconsistent resource scope")
    return group, kind, namespace, meta["name"]


def canonical(value):
    # Type-sensitive comparison, including booleans in lists and arbitrary maps.
    return json.dumps(value, sort_keys=True, allow_nan=False)


def objects(text, namespace):
    result = {}
    for doc in yaml.load_all(text, Loader=UniqueLoader):
        if doc is None:
            continue
        key = identity(doc, namespace)
        if key in result:
            raise Rejected("Duplicate resource identity")
        canonical(doc)
        result[key] = doc
    return result


def render_objects(child, tree):
    src = source(child)
    namespace = child["spec"]["destination"]["namespace"]
    folder = repo_path(src["path"], tree)
    if "helm" in src or (folder / "Chart.yaml").is_file():
        if (folder / "crds").exists():
            raise Rejected("Chart CRDs require separate review")
        values = objects(render_chart(child, tree), namespace)
        repeated = objects(render_chart(child, tree), namespace)
        if values.keys() != repeated.keys() or any(canonical(doc) != canonical(repeated[k]) for k, doc in values.items()):
            raise Rejected("Unstable chart output")
        return "helm", values
    if set(src) != {"repoURL", "targetRevision", "path"}:
        raise Rejected("Expected plain Kustomize")
    local_kustomization(folder, tree, set())
    result = run(["kubectl", "kustomize", str(folder)], capture_output=True)
    return "kustomize", objects(result.stdout, namespace)


# Only public structural paths can enter a report. Stop before arbitrary map
# keys, Secret data, env values, arguments, annotations and template overrides.
FIELDS = set("""
    apiVersion metadata labels annotations finalizers spec template replicas minReadySeconds
    selector strategy rolloutStrategy containers initContainers image ports env envFrom
    resources readinessProbe livenessProbe startupProbe securityContext serviceAccountName
    volumes volumeMounts args command type rules tls endpoints data stringData binaryData
    ingress egress podSelector storageClassName accessModes roleRef subjects
""".split())
DESCEND = {"metadata", "spec", "template", "containers", "initContainers"}


def field_changes(before, after, prefix=""):
    if canonical(before) == canonical(after):
        return
    if isinstance(before, dict) and isinstance(after, dict):
        for key in sorted(before.keys() | after.keys()):
            name = key if key in FIELDS else "*"
            path = f"{prefix}.{name}" if prefix else name
            if key not in before or key not in after:
                yield path, "added" if key in after else "removed"
            elif key in DESCEND:
                yield from field_changes(before[key], after[key], path)
            elif canonical(before[key]) != canonical(after[key]):
                yield path, "modified"
    elif isinstance(before, list) and isinstance(after, list) and len(before) == len(after):
        for index, (old, new) in enumerate(zip(before, after)):
            yield from field_changes(old, new, f"{prefix}[{index}]")
    else:
        yield prefix, "modified"


def resource_changes(before, after):
    changes = []
    for key in sorted(before.keys() | after.keys()):
        group, kind, namespace, name = key
        row = {"group": group, "kind": kind, "namespace": namespace, "name": name}
        if key not in before or key not in after:
            row["change"] = "added" if key in after else "removed"
        else:
            fields = sorted(set(field_changes(before[key], after[key])))
            if not fields:
                continue
            row.update(change="modified", fields=[{"path": p, "change": c} for p, c in fields])
        changes.append(row)
    return changes
