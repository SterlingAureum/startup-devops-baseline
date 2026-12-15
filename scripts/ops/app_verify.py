"""Bind application checks to one inventory entry and one clean GitOps snapshot."""
from contextlib import contextmanager, redirect_stdout
import json
from pathlib import Path
import subprocess
import sys
import tempfile

import yaml

from configuration import ROOT, OpsError, endpoint_manifest, load_yaml, require
from connections import atomic_write, indexed
import local
from common import COMMIT, Rejected, config
import runtime_verify


def selection(args, env):
    """Resolve intent without contacting a cluster or reading Terraform state."""
    manifest = args.root_manifest
    if env["driver"] == "kind":
        context = "kind-" + args.cluster
    else:
        from aws_preflight import cluster_name, deployment_inputs, local_file
        target = args.aws_target
        tfvars = local_file(env["terraform"].get("variables_file"), args.config.expanduser().resolve().parent)
        values = deployment_inputs(target.terraform_root, tfvars)
        context = cluster_name(values, target.stage, env["aws"]["region"])
        manifest = endpoint_manifest(target, env["database"]["mode"], values.get("demo_endpoint_mode", "https"))
    root = load_yaml((ROOT / manifest).read_text())
    meta, src = root["metadata"], root["spec"]["source"]
    require(meta.get("namespace", "argocd") == env["argocd"]["namespace"],
            "Argo CD namespace differs from the selected GitOps root")
    if env["driver"] == "kind":
        require(meta["name"] == args.root_application and src["repoURL"] == args.repo_url,
                "Choose the GitOps checkout matching the inventory repository and root Application")
    return {"inventory_environment": args.env, "environment": env["delivery_environment"],
            "context": context, "profile": src["path"], "root_manifest": manifest}


@contextmanager
def connection(args, env, context):
    if env["driver"] == "kind":
        driver = local.Driver(args)
        with driver.kubernetes():
            yield runtime_verify.reader(Path(driver.kubeconfig), context)
        return

    from aws_deploy import operator_cluster, run
    cluster = operator_cluster(env, context)
    live = json.loads(cluster.aws("eks", "describe-cluster", "--name", context))["cluster"]
    aws = env["aws"]
    expected = f"arn:aws:eks:{aws['region']}:{aws['expected_account_id']}:cluster/{context}"
    require(live["status"] == "ACTIVE" and live["arn"] == expected, "Unexpected EKS cluster or status")
    with tempfile.TemporaryDirectory(prefix="baseline-app-verify-") as folder:
        path = Path(folder) / "config"
        raw = run(["aws", "eks", "update-kubeconfig", "--dry-run", "--alias", context,
                   "--name", context, "--kubeconfig", str(path)], cluster.env)
        kube = load_yaml(raw)
        selected = indexed(kube, "contexts")[context]["context"]
        server = indexed(kube, "clusters")[selected["cluster"]]["cluster"]
        require(kube["current-context"] == context and selected["cluster"] == expected
                and server["server"] == live["endpoint"], "Generated kubeconfig differs from selected EKS cluster")
        atomic_write(path, raw)
        yield runtime_verify.reader(path, context, env=cluster.env)


def checks(cfg, name):
    standard = cfg["application"]
    entry = standard if name == standard["release_name"] else cfg["additional_apps"][name]
    settings = entry.get("http_check", {})
    require(isinstance(settings, dict) and not set(settings) - {"expect_json", "metric"}
            and all(isinstance(value, str) and value for value in settings.values()),
            f"{name}: http_check accepts only nonempty expect_json and metric strings")
    return settings


def targets(cfg, selected, app, revision, http):
    plan = runtime_verify.runtime_plan(cfg, app, selected["environment"], selected["profile"])
    require(plan["targets"], "No registered applications bound to the selected profile")
    # As in environment verify, an explicit SHA asserts the snapshot, not a pin.
    if revision and COMMIT.fullmatch(revision):
        require(plan["gitops_revision"] == revision, "Requested SHA differs from the clean checkout")
        revision = None
    prepared = []
    for row in plan["targets"]:
        name = row["app"]
        require(row["root_manifest"] == selected["root_manifest"], "Unexpected GitOps root in plan")
        options = checks(cfg, name) if http else {}
        try:
            target = runtime_verify.prepare(cfg, {**plan, "targets": [row]}, revision, http=http, **options)
        except Rejected as error:
            raise OpsError(f"{name}: {error}") from error
        prepared.append(target)
    return prepared


def run(args, env, revision, timeout):
    report = {"kind": "application-verification", "result": "failed", "applications": [],
              "http_requested": args.http, "timeout_per_app": timeout}
    try:
        selected = selection(args, env)
        report.update(selected)
        cfg = config()
        if args.app is not None:
            require(args.app == cfg["application"]["release_name"] or args.app in cfg["additional_apps"],
                    f"Unknown registered application: {args.app}")
        if args.dry_run:
            print(json.dumps({**selected, "command": "verify", "app": args.app, "all_apps": args.all_apps,
                              "http": args.http, "requested_revision": revision, "timeout_per_app": timeout,
                              "executed": False}, indent=2))
            return 0
        prepared = targets(cfg, selected, args.app, revision, args.http)
        report["gitops_revision"] = prepared[0]["revision"]
        # Keep lifecycle diagnostics out of the JSON stream, including kind exports.
        with redirect_stdout(sys.stderr), connection(args, env, selected["context"]) as get:
            for target in prepared:
                item = {"app": target["app"], "result": "failed", **runtime_verify.describe(target)}
                report["applications"].append(item)
                try:
                    item["observed"] = runtime_verify.verify(get, target, timeout)
                    item["result"] = "passed"
                except Rejected as error:
                    item["reason"] = str(error)
        if all(item["result"] == "passed" for item in report["applications"]):
            refs = {item["observed"]["target_revision"] for item in report["applications"]}
            require(len(refs) == 1, "Root tracking ref changed between application checks")
            report["result"] = "passed"
    except (OpsError, Rejected) as error:
        report["reason"] = str(error)
    except (KeyError, ValueError, TypeError, AttributeError, OSError, subprocess.SubprocessError, yaml.YAMLError) as error:
        report["reason"] = f"Invalid input, API response or unavailable tool ({type(error).__name__})"
    print(json.dumps(report, indent=2))
    return 0 if report["result"] == "passed" else 1
