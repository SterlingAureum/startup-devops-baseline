"""Provision the selected personal AWS Terraform root and bootstrap its standard GitOps stack."""
from copy import deepcopy
from contextlib import contextmanager
import fcntl
import hashlib
import json
import os
from pathlib import Path
import secrets
import shlex
import sys
import subprocess
import tempfile
import time

import yaml

import ops_log
from aws_retention import live_database_storage
from aws_database import database_variables
from aws_cnpg import wait_for_cnpg
from aws_preflight import execution_root, inspect, kustomize, local_file
from aws_state import check_selected_state, initialize_backend, lifecycle_directory
from aws_standard_demo import complete, seed_database, refresh_consumers, reconcile_dns
from aws_provision import provision
from configuration import cli_hint, ROOT, OpsError, load_yaml, require
from connections import atomic_write, aws_private_path, kubectl_hint

CONNECTION_PHASES = ["check selected Terraform outputs and live EKS identity", "refresh dedicated kubeconfig"]
ARGO = "argocd"


def deployment_phases(mode):
    phases = ["check root Application and target namespaces for deletion",
              "prepare service accounts and Grafana credentials",
              "install pinned Argo CD, seed ALB Application and sync selected root"]
    if mode == "cnpg":
        phases.extend(["configure CNPG backups and wait for PostgreSQL",
                       "reconcile the demo credential and wait for ready replicas"])
    return phases + ["resolve the demo endpoint and check GitOps applications"]


def run(argv, env, data=None, private=False):
    result = ops_log.invoke(subprocess.run, argv, private=private, input=data, text=True, capture_output=True, env=env)
    if result.returncode:
        detail = ops_log.error_detail(argv, result.stderr, private=private)
        raise OpsError(f"{argv[0]} failed: {detail}")
    return result.stdout


@contextmanager
def lifecycle_lock(account, region, cluster):
    folder = lifecycle_directory(account, region, cluster)
    folder.mkdir(parents=True, mode=0o700, exist_ok=True)
    with (folder / "destroy.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise OpsError(f"Another lifecycle command for {cluster} is running on this workstation") from error
        yield folder


def reopen_receipt(journal):
    previous = set(journal.get("prior_snapshots", [])) | set(journal["snapshots"].values())
    journal["volumes"] = sorted(set(journal.get("volumes", [])) | set(journal["snapshots"]))
    journal.update(prior_snapshots=sorted(previous), snapshots={}, cleaned=False, complete=False)


class Cluster:
    def __init__(self, context, env, timeout, path):
        self.context = context
        self.env = env
        self.timeout = timeout
        self.path = path

    def aws(self, *args, data=None, private=False):
        return run(["aws", *args, "--output", "json"], self.env, data, private)

    def k(self, *args, data=None, private=False):
        return run(["kubectl", "--kubeconfig", str(self.path), "--context", self.context,
                    *args], self.env, data, private)

    def obj(self, ns, resource):
        raw = self.k("-n", ns, "get", resource, "--ignore-not-found", "--request-timeout=30s", "-o", "json")
        return json.loads(raw) if raw.strip() else None

    def until(self, description, read):
        print("Waiting for " + description, flush=True)
        started = time.monotonic()
        deadline = started + self.timeout
        heartbeat = started + 60
        while True:
            value = read()
            if value:
                return value
            now = time.monotonic()
            if now >= deadline:
                raise OpsError(f"Timed out: {description}. Inspect Applications and events with {self.path}")
            if now >= heartbeat:
                ops_log.event("wait", f"{description} ({now - started:.0f}s elapsed)")
                heartbeat = now + 60
            time.sleep(5)

    def exists(self, ns, resource):
        return self.until(ns + "/" + resource, lambda: self.obj(ns, resource))

    def ready(self, ns, resource, condition="Ready"):
        self.exists(ns, resource)
        self.k("-n", ns, "wait", "--for=condition=" + condition, resource, f"--timeout={self.timeout}s")

    def apply(self, document):
        metadata = document["metadata"]
        ops_log.event("target", f"Apply {document['kind']} {metadata.get('namespace', '')}/{metadata['name']}")
        self.k("apply", "-f", "-", data=json.dumps(document))

    def namespace(self, name, labels=None):
        self.apply({"apiVersion": "v1", "kind": "Namespace", "metadata": {"name": name, "labels": labels or {}}})

    def irsa(self, ns, name, arn):
        self.apply({"apiVersion": "v1", "kind": "ServiceAccount", "metadata": {
            "name": name, "namespace": ns, "annotations": {"eks.amazonaws.com/role-arn": arn}}})


def prepare(g, out):
    g.namespace(ARGO)
    g.namespace("observability")
    g.namespace("external-secrets", {"pod-security.kubernetes.io/enforce": "restricted",
                                     "pod-security.kubernetes.io/enforce-version": "v1.30",
                                     "pod-security.kubernetes.io/warn": "restricted",
                                     "pod-security.kubernetes.io/audit": "restricted"})
    g.irsa("kube-system", "aws-load-balancer-controller", out["aws_load_balancer_controller_role_arn"])
    g.irsa("kube-system", "karpenter", out["karpenter_controller_role_arn"])
    if out.get("database_mode", "cnpg") == "cnpg":
        g.namespace("data-platform")
        g.irsa("external-secrets", "external-secrets", out["external_secrets_role_arn"])
        g.irsa("data-platform", "postgresql-baseline", out["cnpg_backup_role_arn"])
    else:
        # The shared ESO chart uses an externally prepared ServiceAccount.
        g.apply({"apiVersion": "v1", "kind": "ServiceAccount", "metadata": {
            "name": "external-secrets", "namespace": "external-secrets"}})

    name = "observability-grafana-admin"
    existing = g.obj("observability", "secret/" + name)
    if existing is None:
        document = {"apiVersion": "v1", "kind": "Secret", "metadata": {"name": name},
                    "stringData": {"admin-user": "admin", "admin-password": secrets.token_urlsafe(36)}}
        g.k("-n", "observability", "create", "-f", "-", data=json.dumps(document), private=True)
    else:
        require(all(existing.get("data", {}).get(k) for k in ("admin-user", "admin-password")),
                "Existing Grafana Secret is missing an admin key")


def check_deploy_target(g, root, children):
    namespaces = {ARGO, root["spec"]["destination"]["namespace"]}
    namespaces.update(child["spec"]["destination"]["namespace"] for child in children.values())
    live = json.loads(g.k("get", "namespaces", "--request-timeout=30s", "-o", "json"))["items"]
    deleting = ["namespace/" + ns["metadata"]["name"] for ns in live
                if ns["metadata"]["name"] in namespaces and
                (ns["metadata"].get("deletionTimestamp") or ns.get("status", {}).get("phase") == "Terminating")]
    adding_database = False
    # A new EKS cluster has no Argo CD CRDs yet.
    if g.obj(ARGO, "crd/applications.argoproj.io"):
        resource = "applications.argoproj.io/" + root["metadata"]["name"]
        app = g.obj(ARGO, resource)
        if app and app["metadata"].get("deletionTimestamp"):
            deleting.append(ARGO + "/" + resource)
        if app and not deleting:
            source = app["spec"]["source"]
            desired = root["spec"]["source"]
            if source.get("path") != desired["path"]:
                stage = Path(desired["path"]).name
                adding_database = (stage in ("dev", "test") and desired["path"] == f"clusters/aws/overlays/{stage}"
                                   and source.get("path") in (f"clusters/aws/profiles/{stage}-no-database",
                                                              f"clusters/aws/profiles/{stage}-prepare-database")
                                   and source.get("repoURL") == desired["repoURL"]
                                   and source.get("targetRevision") == desired["targetRevision"]
                                   and app["spec"].get("destination") == root["spec"]["destination"]
                                   and app["spec"].get("project") == root["spec"]["project"])
                require(adding_database, "Unexpected live root Application. Only an in-place database addition is supported.")
    require(not deleting, "Deploy blocked by deletion in progress: " + ", ".join(deleting) +
            ". Finish cleanup before redeploying.")
    return adding_database


def enable_database(g, root, children, out, manifest, adopt):
    # Argo can reconcile this intermediate root across CLI restarts while the app
    # keeps its database-free configuration. The same path resumes this phase.
    staged = deepcopy(root)
    stage = Path(root["spec"]["source"]["path"]).name
    staged["spec"]["source"]["path"] = f"clusters/aws/profiles/{stage}-prepare-database"
    names = gitops(g, staged, children, out, manifest)
    # ESO already runs in database-free dev. Recreate its Pods so IRSA admission
    # picks up the role added by prepare() before the consumer begins syncing.
    g.exists("external-secrets", "deployment/external-secrets")
    g.k("-n", "external-secrets", "rollout", "restart", "deployment/external-secrets")
    g.k("-n", "external-secrets", "rollout", "status", "deployment/external-secrets", f"--timeout={g.timeout}s")
    version = seed_database(g, out, adopt, refresh=False)
    g.apply(root)
    refresh_consumers(g, version)
    reconcile_dns(g, out)
    return names


def gitops(g, root, children, out, argo_manifest):
    controller = "statefulset/argocd-application-controller"
    existing = g.obj(ARGO, controller)
    if existing and existing["spec"].get("replicas") == 0:
        print("Resuming the suspended Argo CD application controller", flush=True)
        g.k("-n", ARGO, "scale", controller, "--replicas=1", "--current-replicas=0")
    g.k("apply", "-n", ARGO, "--server-side", "-f", argo_manifest)
    for resource in ("deployment/argocd-repo-server", "deployment/argocd-server",
                     "statefulset/argocd-application-controller"):
        g.k("-n", ARGO, "rollout", "status", resource, f"--timeout={g.timeout}s")

    alb = children["aws-load-balancer-controller"]
    alb["spec"]["source"]["helm"]["valuesObject"]["vpcId"] = out["vpc_id"]
    g.apply(alb)
    g.apply(root)
    if out.get("database_mode", "cnpg") == "cnpg":
        configure_database(g, out)
    return set(children) | {root["metadata"]["name"]}


def configure_database(g, out):
    g.ready("data-platform", "crd/objectstores.barmancloud.cnpg.io", "Established")
    resource = "objectstores.barmancloud.cnpg.io/postgresql-baseline-backup"
    store = g.exists("data-platform", resource)
    destination = "s3://" + out["cnpg_backup_bucket_name"] + "/postgresql-baseline"
    current = store["spec"]["configuration"]["destinationPath"]
    if out.get("environment_name") == "dev" and current != destination:
        # A new cluster with a retained bucket needs its own WAL archive.
        generation = hashlib.sha256(out["eks_cluster_endpoint"].encode()).hexdigest()[:20]
        destination += "/" + generation
    if current != destination:
        require(current == "s3://__CNPG_BACKUP_BUCKET__/postgresql-baseline", "Unexpected live backup destination")
        path = "/spec/configuration/destinationPath"
        patch = [{"op": "test", "path": path, "value": current}, {"op": "replace", "path": path, "value": destination}]
        g.k("-n", "data-platform", "patch", resource, "--type=json", "-p", json.dumps(patch))
    g.ready("data-platform", "crd/clusters.postgresql.cnpg.io", "Established")
    wait_for_cnpg(g, "data-platform", "postgresql-baseline")


def check_apps(g, names):
    last = None

    def converged():
        nonlocal last
        apps = json.loads(g.k("-n", ARGO, "get", "applications", "-o", "json"))["items"]
        healthy = {app["metadata"]["name"] for app in apps
                   if app.get("status", {}).get("sync", {}).get("status") == "Synced"
                   and app["status"].get("health", {}).get("status") == "Healthy"}
        pending = sorted(names - healthy)
        if pending != last and pending:
            print("Pending Applications: " + ", ".join(pending), flush=True)
        last = pending
        return not pending
    g.until("expected Applications to be Synced and Healthy", converged)


def operator_cluster(env, name):
    aws = env["aws"]
    settings = dict(os.environ, AWS_REGION=aws["region"], AWS_DEFAULT_REGION=aws["region"], AWS_PAGER="")
    if aws.get("profile"):
        settings["AWS_PROFILE"] = aws["profile"]
    path = aws_private_path(aws["expected_account_id"], aws["region"], name)
    g = Cluster(name, settings, env.get("timeout", 1800), path)
    caller = json.loads(g.aws("sts", "get-caller-identity"))
    require(caller["Account"] == aws["expected_account_id"], "AWS caller account differs from inventory")
    if aws.get("role_arn"):
        name = aws["role_arn"].rsplit("/", 1)[-1]
        require(caller["Arn"].startswith(f"arn:aws:sts::{caller['Account']}:assumed-role/{name}/"),
                "Select operator credentials for the configured role")
    return g


def deploy(selected, env, config, adopt=None, *, operation="deploy", confirm=None):
    with ops_log.phase("Check personal deployment inputs"):
        report = inspect(selected, env, config, personal=True)
    require(operation in ("plan", "create", "up", "deploy"), "Unknown AWS provisioning operation")
    require(confirm is None or (operation in ("up", "create") and confirm == report["cluster"]),
            "Provisioning requires --confirm " + report["cluster"])
    require(not adopt or report.get("database_mode") != "none", "Demo credential adoption requires CNPG")
    g = operator_cluster(env, report["cluster"])
    ops_log.event("target", f"cluster={g.context} verified_account={env['aws']['expected_account_id']}")
    with lifecycle_lock(env["aws"]["expected_account_id"], env["aws"]["region"], g.context) as folder:
        deploy_stack(g, report, env, config, folder, adopt, operation=operation, confirm=confirm)

    if operation in ("plan", "create", "up") and confirm is None:
        print(f"Preview complete for {g.context}. Terraform apply was not run.")
        if operation in ("create", "up"):
            command = cli_hint(operation, selected.inventory_name, config)
            if adopt:
                command.extend(["--adopt-demo-secret-version", adopt])
            command.extend(["--confirm", g.context])
            print("To generate a new plan and immediately apply it after CLI checks, run:")
            print("[next] " + shlex.join(command))


@contextmanager
def deployment_workspace():
    directory = tempfile.TemporaryDirectory(prefix="aws-deploy-")
    try:
        print(f"Temporary Terraform working directory (this run only): {directory.name}", flush=True)
        yield directory.name
    finally:
        already_failing = sys.exc_info()[0] is not None
        try:
            directory.cleanup()
        except OSError:
            print(f"Temporary directory cleanup failed. Inspect {directory.name}", file=sys.stderr, flush=True)
            if not already_failing:
                raise
        else:
            print("Temporary working directory removed. No plan file retained there.", flush=True)


def deploy_stack(g, report, env, config, folder, adopt=None, *, operation="deploy", confirm=None):
    settings = g.env
    tf = env["terraform"]
    base = config.expanduser().resolve().parent
    source = ROOT / tf["root"]
    with deployment_workspace() as tmp:
        tfenv = dict(settings, TF_DATA_DIR=tmp + "/terraform", TF_WORKSPACE="default")
        require(not any(v for k, v in tfenv.items() if k.startswith("TF_CLI_ARGS")),
                "Unset TF_CLI_ARGS overrides before provisioning")
        if operation != "deploy":
            print(f"Initializing {source.relative_to(ROOT)} for {g.context} (default workspace)", flush=True)
            # Use the same variable sources that personal preflight inspected.
            tfenv = {k: v for k, v in tfenv.items() if not k.startswith("TF_VAR_")}
        actual = execution_root(source, tf["backend"], tmp)
        terraform = ["terraform", "-chdir=" + str(actual)]
        initialize_backend(run, terraform, tfenv, source, tf["backend"], base)
        summary = check_selected_state(g, report, operation,
                                       pull=lambda: run(terraform + ["state", "pull"], tfenv))
        if (operation != "deploy" and report.get("database_mode") == "none"
                and summary.get("database_storage")):
            summary = live_database_storage(g, report, summary)
        if operation != "deploy":
            variables = local_file(tf["variables_file"], base)
            provision(g, terraform, tfenv, variables, Path(tmp) / "create.tfplan", folder, confirm,
                      implicit=database_variables(report.get("database_mode", "cnpg"), summary),
                      adding_database=summary.get("cluster_database_mode") == "none"
                      and report.get("database_mode", "cnpg") == "cnpg")
            if confirm is None:
                return
        stage = "Verify cluster connection" if operation == "create" else "Verify connection and deploy GitOps stack"
        hint = "Terraform apply completed in this run." if confirm else "Inspect the selected cluster."
        with ops_log.phase(stage, failure=hint):
            outputs = json.loads(run(terraform + ["output", "-json"], tfenv, private=True))
            out = {key: value["value"] for key, value in outputs.items()}
            apply_outputs(g, report, env, out, folder, Path(tmp), adopt, operation=operation)


def apply_outputs(g, report, env, out, folder, tmp, adopt, *, operation="deploy"):
    require(out.get("demo_endpoint_mode", "https") == report.get("demo_endpoint_mode", "https"),
            "Endpoint mode differs from applied Terraform state. Check the selected inputs and plan.")
    require(out.get("database_mode", "cnpg") == report.get("database_mode", "cnpg"),
            "Selected database mode differs from applied Terraform state. Run plan then up before deploying a new capability.")
    require(out.get("eks_cluster_name"), "Infrastructure is absent from outputs; run plan then create for the selected inventory entry")
    require(out.get("environment_name") == report["stage"] and out["eks_cluster_name"] == g.context,
            "Terraform output cluster differs from inventory")
    try:
        live = json.loads(g.aws("eks", "describe-cluster", "--name", g.context))["cluster"]
    except OpsError as error:
        if "(ResourceNotFoundException)" in str(error):
            raise OpsError(f"EKS cluster {g.context} is absent; use plan then create for the selected inventory entry") from error
        raise
    require(live["status"] == "ACTIVE" and live["endpoint"] == out["eks_cluster_endpoint"]
            and live["resourcesVpcConfig"]["vpcId"] == out["vpc_id"], "Live EKS differs from Terraform")
    raw = run(["aws", "eks", "update-kubeconfig", "--dry-run", "--alias", g.context,
               "--name", g.context, "--kubeconfig", str(tmp / "config")], g.env)
    kube = yaml.safe_load(raw)
    require(kube["current-context"] == g.context and kube["clusters"][0]["cluster"]["server"] == live["endpoint"],
            "Generated kubeconfig differs from EKS")
    atomic_write(g.path, raw)
    print(f"Dedicated kubeconfig: {g.path}", flush=True)
    if operation == "create":
        print(kubectl_hint(g.path, g.context), flush=True)
        return
    root = load_yaml((ROOT / report["gitops_root"]).read_text())
    children = {doc["metadata"]["name"]: doc for doc in kustomize(root["spec"]["source"]["path"])
                if doc and doc["kind"] == "Application"}
    adding_database = check_deploy_target(g, root, children)
    # A successful redeploy can change data on the same EBS volume IDs.
    # Invalidate the previous cleanup checkpoint before the first cluster write.
    for receipt in folder.glob("*.json"):
        journal = json.loads(receipt.read_text())
        if journal.get("vpc") == out["vpc_id"] and journal.get("endpoint") == live["endpoint"]:
            reopen_receipt(journal)
            atomic_write(receipt, json.dumps(journal, indent=2))
    g.k("get", "nodes")
    prepare(g, out)
    if adding_database:
        names = enable_database(g, root, children, out, env["argocd"]["manifest"], adopt)
    else:
        names = gitops(g, root, children, out, env["argocd"]["manifest"])
        complete(g, out, adopt)
    check_apps(g, names)
    print(kubectl_hint(g.path, g.context))
    print(f"AWS {report['stage']} GitOps stack converged. Runtime qualification is a separate workflow.")
