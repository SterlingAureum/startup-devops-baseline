"""Bind physical cluster references in the standard AWS root Application."""
import json


def patch(kind, name, changes):
    group = {"Application": "argoproj.io", "EC2NodeClass": "karpenter.k8s.aws",
             "ExternalSecret": "external-secrets.io"}[kind]
    return {"target": {"group": group, "kind": kind, "name": name}, "patch": json.dumps(changes)}


def replace(path, value):
    return {"op": "replace", "path": path, "value": value}


def cluster_patches(stage, cluster):
    project = cluster.removesuffix("-" + stage)
    if project == "startup-devops-baseline":
        return []
    helm = "/spec/source/helm/valuesObject"
    patches = [
        patch("Application", "aws-load-balancer-controller", [replace(helm + "/clusterName", cluster)]),
        patch("Application", "karpenter", [
            replace(helm + "/settings/clusterName", cluster),
            replace(helm + "/settings/interruptionQueue", cluster + "-karpenter-interruptions"),
        ]),
        patch("Application", "monitoring-aws-" + stage, [
            replace(helm + "/prometheus/prometheusSpec/externalLabels/cluster", cluster),
            replace(helm + "/extraManifests/0/parameters/tagSpecification_1", "Project=" + project),
            replace(helm + "/extraManifests/1/parameters/tagSpecification_1", "Project=" + project),
        ]),
        patch("Application", "observability-views-aws-" + stage, [
            {"op": "test", "path": "/spec/source/helm/parameters/1/name", "value": "cluster"},
            replace("/spec/source/helm/parameters/1/value", cluster),
        ]),
    ]
    for name in ("application", "application-fis", "database"):
        updates = [replace("/spec/role", cluster + "-karpenter-node-role"),
                   replace("/spec/tags/Name", cluster + "-karpenter-" + name),
                   replace("/spec/tags/Project", project)]
        for selector in ("subnetSelectorTerms", "securityGroupSelectorTerms"):
            updates.append(replace(f"/spec/{selector}/0/tags/karpenter.sh~1discovery", cluster))
        if name == "application-fis":
            updates.append(replace("/spec/tags/KarpenterFISTest", cluster + "-spot-interruption"))
        patches.append(patch("EC2NodeClass", name, updates))

    # The ExternalSecret is rendered by a child Kustomize Application.
    secret = patch("ExternalSecret", "demo-api-postgresql", [
        {"op": "test", "path": "/spec/data/0/secretKey", "value": "DATABASE_URL"},
        replace("/spec/data/0/remoteRef/key", cluster + "/demo-api/postgresql"),
    ])
    patches.append(patch("Application", "external-secrets-startup-apps", {
        "apiVersion": "argoproj.io/v1alpha1", "kind": "Application",
        "metadata": {"name": "external-secrets-startup-apps", "namespace": "argocd"},
        "spec": {"source": {"kustomize": {"patches": [secret]}}},
    }))
    return patches
