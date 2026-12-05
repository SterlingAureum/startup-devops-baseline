"""Prepare credentials for the baseline kind monitoring release before Argo sync."""
import base64
import json
import secrets
import subprocess

from configuration import OpsError, require


ADMIN_SECRET = "observability-grafana-admin"
LEGACY_SECRET = "observability-metrics-grafana"
KEYS = ("admin-user", "admin-password")


def credentials(secret):
    data = secret.get("data") or {}
    try:
        if all(base64.b64decode(data[key], validate=True) for key in KEYS):
            return {key: data[key] for key in KEYS}
    except (KeyError, TypeError, ValueError):
        pass
    raise OpsError("Grafana Secret needs nonempty admin-user and admin-password keys")


def create(kube, manifest):
    # Kubernetes validation errors can echo the submitted object. Keep the body
    # and the API response out of both normal and verbose diagnostics.
    try:
        kube("create", "-f", "-", input=json.dumps(manifest))
    except subprocess.CalledProcessError as error:
        if "(AlreadyExists)" in (error.stderr or ""):
            return False
        raise OpsError("Could not create " + manifest["kind"] + "/" + manifest["metadata"]["name"]) from None
    return True


def prepare(kube, children):
    for child in children:
        source = child["spec"]["source"]
        helm = source.get("helm", {})
        if source.get("chart") != "kube-prometheus-stack" or helm.get("releaseName") != "observability-metrics":
            continue
        grafana = helm.get("valuesObject", {}).get("grafana", {})
        if grafana.get("enabled", True) and grafana.get("admin", {}).get("existingSecret") == ADMIN_SECRET:
            ensure_secret(kube, child["spec"]["destination"]["namespace"])


def ensure_secret(kube, namespace):
    def read(name):
        raw = kube("-n", namespace, "get", "secret", name, "--ignore-not-found", "-o", "json").stdout
        return json.loads(raw) if raw.strip() else None

    target = read(ADMIN_SECRET)
    if target is not None:
        credentials(target)
        print("Using existing Grafana Secret " + namespace + "/" + ADMIN_SECRET)
        return
    if not kube("get", "namespace", namespace, "--ignore-not-found", "-o", "name").stdout.strip():
        create(kube, {"apiVersion": "v1", "kind": "Namespace", "metadata": {"name": namespace}})
    legacy = read(LEGACY_SECRET)
    manifest = {"apiVersion": "v1", "kind": "Secret", "type": "Opaque",
                "metadata": {"name": ADMIN_SECRET, "namespace": namespace}}
    if legacy is None:
        manifest["stringData"] = {"admin-user": "admin", "admin-password": secrets.token_urlsafe(36)}
    else:
        manifest["data"] = credentials(legacy)
    if not create(kube, manifest):
        target = read(ADMIN_SECRET)
        require(target is not None, "Grafana Secret disappeared during deployment; retry deploy")
        credentials(target)
        action = "Reused"
    else:
        action = "Migrated admin keys to" if legacy is not None else "Created"
    print(f"{action} Grafana Secret {namespace}/{ADMIN_SECRET}")
