#!/usr/bin/env python3
"""Verify a workload and optionally probe its readiness Service. No promotions or cluster writes."""
import argparse
import json
from pathlib import Path
import re
import subprocess
import sys
import time
from urllib.parse import urlencode

import yaml

import runtime_http
from common import COMMIT, DIGEST, Rejected, UniqueLoader, config, git, valid_git_revision
from gitops import source
from offline import require
from runtime_plan import runtime_plan, workload_identity


class Pending(Rejected):
    """An observation that may change as reconciliation progresses."""


def ready(ok, message):
    if not ok:
        raise Pending(message)


def select(plan):
    revision = plan["gitops_revision"]
    require(revision and COMMIT.fullmatch(revision), "Use a clean checkout of the intended GitOps commit")
    rows = plan["targets"]
    require(len(rows) == 1, "Select one --profile from runtime-plan: " + ", ".join(t["profile"] for t in rows))
    target = rows[0]
    require(target["image"]["digest"], "A tag-only image cannot be verified by digest")
    manifest = yaml.load(git("show", f"{revision}:{target['root_manifest']}"), Loader=UniqueLoader)
    return {**target, "revision": revision, "repository": source(manifest)["repoURL"]}


def reader(kubeconfig, context, *, env=None):
    require(kubeconfig.is_file() and context.strip(), "Supply an existing kubeconfig and an explicit context")
    command = ["kubectl", "--kubeconfig", str(kubeconfig.resolve()), "--context", context]

    def get(path, *, raw=False):
        # kubectl serializes a nonzero request timeout as a timeout query parameter.
        # Service proxies forward that query to the app. Bound these GETs locally.
        options = [] if raw else ["--request-timeout=15s"]
        # Keep credentials, Pod environments and raw API responses out of reports.
        try:
            result = subprocess.run([*command, *options, "get", "--raw", path],
                                    capture_output=True, timeout=15 if raw else 20, env=env)
        except subprocess.TimeoutExpired as error:
            raise Pending("Kubernetes request timed out") from error
        if result.returncode:
            label = path.split("?")[0]
            if raw:
                raise Rejected(f"GET {label} failed. Check the endpoint, connectivity and services/proxy access")
            if b"NotFound" in result.stderr:
                raise Pending(f"Waiting for {label}")
            raise Rejected(f"Cannot read {label}. Check context, connectivity and read permissions")
        if raw:
            require(len(result.stdout) <= 2 * 1024 * 1024, "Service response exceeds 2 MiB")
            return result.stdout
        return json.loads(result.stdout)
    return get


def resource_path(api, namespace, resource, name=None):
    for value in ((namespace, name) if name is not None else (namespace,)):
        require(re.fullmatch(r"[a-z0-9][a-z0-9.-]*", value), "Invalid Kubernetes name")
    prefix = "/api/v1" if api == "v1" else "/apis/" + api
    return f"{prefix}/namespaces/{namespace}/{resource}" + (f"/{name}" if name is not None else "")


def check_object(obj, kind, namespace, name):
    meta = obj["metadata"]
    require(obj["kind"] == kind and meta["name"] == name and meta["namespace"] == namespace
            and meta.get("uid") and not meta.get("deletionTimestamp"), f"Unexpected or deleting {kind}/{name}")
    return meta["uid"]


def expected_refs(target, base_branch, requested):
    if target["environment"] != "local":
        require(requested is None, "--target-revision only selects the local GitOps ref")
        return {target["target_revision"]}
    if requested is None:
        return {target["revision"], target["target_revision"], base_branch}
    require(valid_git_revision(requested), "Expected a local branch, HEAD, tag or full commit SHA")
    require(not COMMIT.fullmatch(requested) or requested == target["revision"],
            "The requested SHA differs from the clean checkout")
    return {requested}


def application(get, target, root, required_ref=None):
    cd = target["argocd_namespace"]
    name = target["root_application" if root else "argocd_application"]
    obj = get(resource_path("argoproj.io/v1alpha1", cd, "applications", name))
    uid = check_object(obj, "Application", cd, name)
    src = source(obj)
    destination = obj["spec"]["destination"]
    ref = src.get("targetRevision")
    allowed = {required_ref} if required_ref is not None else target["expected_refs"]
    require(src["repoURL"] == target["repository"] and src["path"] == target["profile" if root else "source_path"]
            and ref in allowed and not destination.get("name")
            and destination["namespace"] == (cd if root else target["namespace"]),
            f"Application/{name}: repository, path, target ref or destination differs from plan "
            f"(expected ref {sorted(allowed)}, observed {ref})")
    status = obj.get("status", {})
    sync = status.get("sync", {})
    ready(sync.get("status") == "Synced" and sync.get("revision") == target["revision"],
          f"Application/{name}: expected Synced at {target['revision']}, observed {sync.get('revision')}")
    ready(not obj.get("operation") and status.get("operationState", {}).get("phase") not in ("Running", "Terminating")
          and not any(c.get("type", "").endswith("Error") for c in status.get("conditions", [])),
          f"Application/{name}: active operation or error")
    if root:
        managed = ("argoproj.io", "Application", cd, target["argocd_application"])
    else:
        ready(status.get("health", {}).get("status") == "Healthy", f"Application/{name}: not Healthy")
        w = target["workload"]
        managed = (w["api_version"].split("/")[0], w["kind"], target["namespace"], w["name"])
    matches = [r for r in status.get("resources", [])
               if (r.get("group"), r["kind"], r.get("namespace"), r["name"]) == managed]
    ready(len(matches) == 1 and matches[0].get("status") == "Synced" and not matches[0].get("requiresPruning"),
          f"Application/{name}: expected a synced {managed[1]}/{managed[3]}")
    if not root and target.get("http_checks"):
        name = target["http"]["service"]
        services = [r for r in status["resources"] if not r.get("group") and r.get("kind") == "Service"
                    and r.get("namespace") == target["namespace"] and r.get("name") == name]
        ready(len(services) == 1 and services[0].get("status") == "Synced" and not services[0].get("requiresPruning"),
              f"Expected the child Application to manage synced Service/{name}")
    return uid, ref


def check_template(template, target):
    annotations = template["metadata"].get("annotations", {})
    if target["renderer"] == "helm":
        require(annotations.get(target["environment_annotation"]) == target["environment"],
                "Standard application environment mismatch")
    if target["source_commit"]:
        require(annotations.get("platform.startup.dev/source-commit") == target["source_commit"],
                "Application source commit mismatch")


def workload(get, target):
    w, ns = target["workload"], target["namespace"]
    kind = w["kind"]
    obj = get(resource_path(w["api_version"], ns, kind.lower() + "s", w["name"]))
    uid = check_object(obj, kind, ns, w["name"])
    spec, status = obj["spec"], obj.get("status", {})
    identity, ref = workload_identity(obj, ns, w["container"])
    require(identity == w and ref == target["image"]["reference"], "Live workload identity or image mismatch")
    check_template(spec["template"], target)
    desired = spec.get("replicas", 1)
    generation = obj["metadata"]["generation"]
    require(type(desired) is int and desired > 0, "A scaled-to-zero workload has no running image to verify")
    ready(int(status.get("observedGeneration", 0)) == int(generation), "Waiting for workload generation")
    counts = {key: status.get(key, 0) for key in ("replicas", "updatedReplicas", "readyReplicas", "availableReplicas")}
    ready(not spec.get("paused") and all(count == desired for count in counts.values()),
          f"{kind}/{w['name']}: expected {desired} active replicas, paused={spec.get('paused', False)}, {counts}")
    stable = None
    if kind == "Rollout":
        stable = status.get("stableRS")
        ready(stable and status.get("phase") == "Healthy" and status.get("currentPodHash") == stable
              and not status.get("pauseConditions") and not status.get("abort"), "Rollout is paused or unstable")
    selector = spec["selector"]
    require(selector.get("matchLabels") and not selector.get("matchExpressions"), "Expected a matchLabels selector")
    labels = ",".join(f"{k}={v}" for k, v in sorted(selector["matchLabels"].items()))
    return uid, generation, desired, stable, labels


def controller(obj, kind):
    refs = [r for r in obj["metadata"].get("ownerReferences", []) if r.get("controller") is True]
    if len(refs) == 1 and refs[0]["kind"] == kind:
        return refs[0]["uid"]
    return None


def check_pods(get, target, state):
    uid, _, desired, stable, labels = state
    ns, w, image = target["namespace"], target["workload"], target["image"]
    query = "?" + urlencode({"labelSelector": labels})
    sets = get(resource_path("apps/v1", ns, "replicasets") + query)["items"]
    owned = {rs["metadata"]["uid"] for rs in sets if controller(rs, w["kind"]) == uid
             and rs["metadata"]["namespace"] == ns and not rs["metadata"].get("deletionTimestamp")}
    pods = get(resource_path("v1", ns, "pods") + query)["items"]
    active = [p for p in pods if not p["metadata"].get("deletionTimestamp")]
    ready(len(active) == desired, f"Expected {desired} active Pods, found {len(active)}")
    observed, pod_uids = {}, {}
    for pod in active:
        meta, status = pod["metadata"], pod.get("status", {})
        name = meta["name"]
        require(meta["namespace"] == ns and controller(pod, "ReplicaSet") in owned,
                f"Pod/{name}: cannot establish workload ownership")
        if stable:
            ready(meta.get("labels", {}).get("rollouts-pod-template-hash") == stable, f"Pod/{name}: not stable")
        ready(status.get("phase") == "Running" and any(c["type"] == "Ready" and c["status"] == "True"
              for c in status.get("conditions", [])), f"Pod/{name}: not Ready")
        check_template(pod, target)
        declared = [c["image"] for c in pod["spec"]["containers"] if c["name"] == w["container"]]
        require(declared == [image["reference"]], f"Pod/{name}: declared image differs from workload")
        actual = [c for c in status.get("containerStatuses", []) if c["name"] == w["container"]]
        ready(len(actual) == 1 and actual[0].get("ready") is True
              and isinstance(actual[0].get("state", {}).get("running"), dict),
              f"Pod/{name}: target container is not running and ready")
        image_id = actual[0].get("imageID", "")
        digest = image_id.split("://", 1)[-1].rsplit("@", 1)[-1]
        require(DIGEST.fullmatch(digest), f"Pod/{name}: imageID has no usable SHA-256 digest")
        require(digest == image["digest"], f"Pod/{name}: imageID digest {digest} differs from {image['digest']}. "
                "Check the running image and any index, platform or config digest differences")
        observed[name] = digest
        if target.get("http_checks"):
            pod_uids[name] = meta["uid"]
    require(len(observed) == desired, "Duplicate Pod identity")
    return observed, pod_uids


def verify_once(get, target):
    root = application(get, target, True)
    _, ref = root
    child = application(get, target, False, ref)
    state = workload(get, target)
    pods, pod_uids = check_pods(get, target, state)
    extra = {}
    if target.get("http_checks"):
        extra["http"] = runtime_http.check(get, target, state[3], pod_uids)
        ready(check_pods(get, target, state) == (pods, pod_uids), "Pods changed during HTTP checks")
    # Catch replacement or revision drift while reading ReplicaSets and Pods.
    ready(workload(get, target) == state and application(get, target, False, ref) == child
          and application(get, target, True, ref) == root, "Workload or Application changed during verification")
    return {**extra, "target_revision": ref, "sync_revision": target["revision"],
            "workload_uid": state[0], "generation": state[1], "replicas": state[2], "pod_digests": pods}


def verify(get, target, timeout=0):
    deadline = time.monotonic() + timeout
    while True:
        try:
            return verify_once(get, target)
        except Pending as error:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise
            print(f"Waiting: {error}", file=sys.stderr)
            time.sleep(min(5, remaining))


def prepare(cfg, plan, ref=None, *, http=False, expect_json=None, metric=None):
    """Bind a single freshly rendered target to the verifier's existing checks."""
    target = select(plan)
    target["expected_refs"] = expected_refs(target, cfg["base_branch"], ref)
    target["environment_annotation"] = cfg["application"]["environment_annotation"]
    if http:
        target["http_checks"] = runtime_http.options(target["http"], expect_json, metric)
    return target


def describe(target):
    return {"expected_refs": sorted(target["expected_refs"]), "profile": target["profile"],
            "gitops_revision": target["revision"], "namespace": target["namespace"],
            "application": target["argocd_application"], "workload": target["workload"],
            "expected_image": target["image"]["reference"], "source_commit": target["source_commit"]}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for key in ("app", "environment", "context"):
        parser.add_argument("--" + key, required=True)
    parser.add_argument("--profile", help="Exact root source path when multiple profiles match")
    parser.add_argument("--target-revision", help="Require this exact local Argo CD targetRevision. "
                        "The checkout SHA is always checked")
    parser.add_argument("--http", action="store_true", help="GET the rendered readiness path via the Service proxy")
    parser.add_argument("--expect-json", metavar="FIELD=VALUE", help="With --http, require one top-level string field")
    parser.add_argument("--metric", help="With --http, require a sample at the matching ServiceMonitor path")
    parser.add_argument("--kubeconfig", type=Path, required=True)
    parser.add_argument("--timeout", type=int, default=0, help="Seconds to retry pending state (default one sample)")
    args = parser.parse_args()
    report = {"kind": "workload-verification", "result": "failed", "app": args.app,
              "environment": args.environment, "context": args.context}
    try:
        require(args.timeout >= 0, "Expected a nonnegative timeout")
        require(args.http or (args.expect_json is None and args.metric is None), "--expect-json and --metric need --http")
        cfg = config()
        if args.http:
            report["http_requested"] = True
        plan = runtime_plan(cfg, args.app, args.environment, args.profile)
        target = prepare(cfg, plan, args.target_revision, http=args.http, expect_json=args.expect_json, metric=args.metric)
        report.update(describe(target))
        observed = verify(reader(args.kubeconfig, args.context), target, args.timeout)
        report.update(result="passed", observed=observed)
    except Rejected as error:
        report["reason"] = str(error)
    except (KeyError, ValueError, TypeError, AttributeError, OSError, subprocess.SubprocessError, yaml.YAMLError) as error:
        report["reason"] = f"Invalid input, API response or unavailable tool ({type(error).__name__})"
    print(json.dumps(report, indent=2))
    return 0 if report["result"] == "passed" else 1


if __name__ == "__main__":
    sys.exit(main())
