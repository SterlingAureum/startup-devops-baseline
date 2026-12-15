"""Resolve expected application identities from the checked-out GitOps tree."""
import yaml

import additional_apps
import runtime_http
from app_bindings import resolve_bindings
from app_release import deployment_image, release_target
from binding_report import parent_specs
from common import COMMIT, DIGEST, ROOT, Rejected, UniqueLoader, git, load_yaml, repo_path
from gitops import render_parent, render_standard


def image_identity(ref, environment):
    """Retain the exact image reference, including an optional registry port."""
    if not isinstance(ref, str):
        raise Rejected(f"{environment}: expected an image reference")
    name, sep, digest = ref.partition("@")
    if not name or any(c.isspace() for c in ref) or (sep and not DIGEST.fullmatch(digest)):
        raise Rejected(f"{environment}: invalid image reference")
    if not sep and environment != "local":
        raise Rejected(f"{environment}: expected a pinned image")
    repository, tag = name, None
    if ":" in name.rsplit("/", 1)[-1]:
        repository, tag = name.rsplit(":", 1)
        if not tag:
            raise Rejected(f"{environment}: empty image tag")
    if not repository or repository.endswith("/"):
        raise Rejected(f"{environment}: invalid image repository")
    return {"reference": ref, "repository": repository, "digest": digest or None, "tag": tag}


def workload_identity(workload, namespace, container):
    meta = workload["metadata"]
    name = meta["name"]
    kind = workload["kind"]
    versions = {"Deployment": "apps/v1", "Rollout": "argoproj.io/v1alpha1"}
    if not name or kind not in versions or workload["apiVersion"] != versions[kind]:
        raise Rejected(f"Unsupported workload identity for {kind}/{name}")
    if meta.get("namespace", namespace) != namespace:
        raise Rejected(f"{kind}/{name}: expected namespace {namespace}")
    pod = workload["spec"]["template"]
    containers = [c for c in pod["spec"]["containers"] if c["name"] == container]
    if not container or len(containers) != 1:
        raise Rejected(f"{kind}/{name}: expected one container named {container}")
    return {"api_version": versions[kind], "kind": kind, "name": name, "container": container}, containers[0]["image"]


def kustomize_target(cfg, app, binding, documents):
    """Use the publisher's named Deployment/container and compare the effective image."""
    deployments = [d for d in documents if d["kind"] == "Deployment"]
    if len(deployments) != 1 or any(d["kind"] == "Rollout" for d in documents):
        raise Rejected(f"{app}: expected one Kustomize Deployment for runtime inspection")
    workload = deployments[0]
    policy = cfg["additional_apps"][app].get("publish", {})
    publish = policy.get("environment")
    published = publish is not None and publish in binding["targets"]
    container = app
    if published:
        if workload["metadata"]["name"] != app:
            raise Rejected(f"{app}: rendered Deployment name differs from the publisher target")
    else:
        containers = workload["spec"]["template"]["spec"]["containers"]
        if len(containers) == 1:
            container = containers[0]["name"]
    identity, ref = workload_identity(workload, binding["namespace"], container)
    manifest = None
    if published:
        manifest = release_target(cfg, app)
        if deployment_image(repo_path(manifest).read_text(), app)[1] != ref:
            raise Rejected(f"{app}: rendered image differs from the published manifest {manifest}")
    return identity, ref, manifest, publish if published else None


def profile_targets(cfg, env, root, children, mode, selected):
    source = root["spec"]["source"]
    profile = source["path"]
    common = {"environment": env, "profile": profile, "root_application": root["metadata"]["name"],
              "argocd_namespace": root["spec"]["destination"]["namespace"],
              "target_revision": source["targetRevision"]}
    bindings = resolve_bindings(cfg, env, root, children, ROOT)
    app = cfg["application"]
    standard = app["release_name"]
    if selected in (None, standard):
        text, child, workload = render_standard(cfg, env, root, children, mode)
        docs = [doc for doc in yaml.load_all(text, Loader=UniqueLoader) if doc]
        identity, ref = workload_identity(workload, app["namespace"], app["container"])
        metadata = workload["spec"]["template"].get("metadata", {})
        commit = metadata.get("annotations", {}).get("platform.startup.dev/source-commit")
        yield {**common, "app": standard, "renderer": "helm", "argocd_application": child["metadata"]["name"],
               "source_path": child["spec"]["source"]["path"], "namespace": app["namespace"],
               "publish_target": env if env == cfg["promotion"]["dev"] else None,
               "release_file": cfg["environments"][env]["release"],
               "source_commit": commit if commit and COMMIT.fullmatch(commit) else None,
               "http": runtime_http.discover(docs, workload, app["namespace"], identity["container"]),
               "workload": identity, "image": image_identity(ref, env)}
    for name, binding in sorted(bindings.items()):
        if selected not in (None, name):
            continue
        docs = additional_apps.render_deployment(repo_path(binding["path"]))
        identity, ref, manifest, publish = kustomize_target(cfg, name, binding, docs)
        workload = next(d for d in docs if d["kind"] == "Deployment")
        yield {**common, "app": name, "renderer": "kustomize", "argocd_application": binding["application"],
               "source_path": binding["path"], "namespace": binding["namespace"],
               "publish_target": publish, "release_file": manifest, "source_commit": None,
               "http": runtime_http.discover(docs, workload, binding["namespace"], identity["container"]),
               "workload": identity, "image": image_identity(ref, env)}


def runtime_plan(cfg, app=None, environment=None, profile=None):
    """List candidate bindings. Environment alone may describe several alternative profiles."""
    extra = additional_apps.app_roots(cfg)
    standard = cfg["application"]["release_name"]
    if standard in extra:
        raise Rejected(f"Duplicate application ID: {standard}")
    registered = {standard, *extra}
    if app is not None and app not in registered:
        raise Rejected(f"Unknown registered application: {app}")
    if environment is not None and environment not in cfg["environments"]:
        raise Rejected(f"Unknown delivery environment: {environment}")
    revision = git("rev-parse", "HEAD")
    dirty = git("status", "--porcelain", "--untracked-files=normal")
    targets = []
    profiles = set()
    for env, manifest, transition, mode in parent_specs(cfg):
        if environment is not None and env != environment:
            continue
        if profile is not None:
            path = transition or load_yaml(repo_path(manifest))["spec"]["source"]["path"]
            if path != profile:
                continue
        root, children = render_parent(cfg, env, manifest, transition=transition)
        path = root["spec"]["source"]["path"]
        if (env, path) in profiles:
            raise Rejected(f"Ambiguous root profile: {env} {path}")
        profiles.add((env, path))
        try:
            for target in profile_targets(cfg, env, root, children, mode, app):
                targets.append({**target, "root_manifest": manifest})
        except Rejected as error:
            raise Rejected(f"{env} {path}: {error}") from error
    if not profiles:
        raise Rejected(f"Unknown root profile for {environment or 'any environment'}: {profile}")
    if profile is None and environment is None:
        known = {path for _, path in profiles}
        for name, entry in cfg["additional_apps"].items():
            unknown = set(entry.get("required_profiles", [])) - known
            if unknown:
                raise Rejected(f"{name}: unknown required profiles {sorted(unknown)}")
    if app is not None and not targets:
        raise Rejected(f"{app}: no GitOps binding in the selected scope")
    if dirty or git("status", "--porcelain", "--untracked-files=normal") or git("rev-parse", "HEAD") != revision:
        revision = None
    return {"schema_version": 1, "mode": "offline", "gitops_revision": revision,
            "registered_apps": sorted(registered), "targets": targets}
