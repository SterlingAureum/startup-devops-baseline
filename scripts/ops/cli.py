"""Environment-scoped lifecycle entrypoint for kind and personal AWS environments."""
import argparse
from contextlib import redirect_stdout
from copy import deepcopy
import json
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import sys
import time

import yaml

import ops_log

from configuration import (EXAMPLE_CONFIG, ROOT, OpsError, cli_hint, delivery_bindings, delivery_target, environment, init_inventory,
                           https_url, init_private_bytes, init_private_file, load_yaml, personal_inventory, require, standard_aws_target,
                           validate_environment)
from connections import aws_private_path, kubectl_hint, private_path
import local
from common import COMMIT

STEPS = {
    "state-bootstrap": ["initialize the shared foundation and export its environment backend"],
    "init-config": ["prepare personal inventory and selected AWS environment inputs"],
    "show": ["read and validate selected environment configuration"],
    "plan": ["initialize the selected AWS backend and preview infrastructure changes"],
    "preflight": ["check selected AWS file inputs", "render GitOps overlay and inspect bootstrap/runtime RBAC declarations"],
    "doctor": ["check installed tools"],
    "create": ["create named kind cluster if absent", "save dedicated kubeconfig", "wait for nodes"],
    "install-argocd": ["save dedicated kubeconfig", "install pinned Argo CD", "wait for controllers"],
    "deploy": ["resolve GitOps ref and fetch snapshot", "render root preflight", "prepare Grafana Secret if requested", "apply root Application"],
    "status": ["save dedicated kubeconfig", "read nodes and Argo Applications"],
    "verify": ["read deployed root", "fetch target source", "render declared child Applications", "check nodes, Argo and Application convergence"],
    "connect": ["save dedicated kubeconfig", "merge owned kind entries into selected user config", "switch its current-context"],
    "destroy": ["require exact cluster-name confirmation", "delete named kind cluster", "remove dedicated config; retain shared config"],
    "up": ["resolve GitOps ref and fetch snapshot", "render root preflight", "create", "install-argocd", "deploy", "verify"],
}


class KindInputError(OpsError):
    """Local input validation stopped the command before contacting kind."""


class SelectEnvironment(argparse.Action):
    def __call__(self, parser, namespace, values, option_string=None):
        namespace.env = values
        namespace.env_defaulted = False


def parser():
    value = argparse.ArgumentParser(description=__doc__)
    value.add_argument("command", choices=STEPS)
    value.add_argument("--config", type=Path, default=personal_inventory())
    value.set_defaults(env="local", env_defaulted=True)
    value.add_argument("--env", action=SelectEnvironment, help="Exact entry name under environments in the selected inventory")
    value.add_argument("--cluster")
    value.add_argument("--repo-url")
    value.add_argument("--revision", help="Track a pushed branch, HEAD or tag, or pin a full SHA. Verify defaults to the deployed ref")
    apps = value.add_mutually_exclusive_group()
    apps.add_argument("--app", help="verify: check one application at the clean checkout SHA")
    apps.add_argument("--all-apps", action="store_true", help="verify: check every app bound to the selected profile")
    value.add_argument("--http", action="store_true", help="verify: probe each selected app's HTTP readiness path through its Service")
    value.add_argument("--timeout", type=int)
    value.add_argument("--http-port", type=int)
    value.add_argument("--https-port", type=int)
    value.add_argument("--node-image")
    value.add_argument("--argocd-manifest")
    value.add_argument("--bootstrap-vars", type=Path, help="state-bootstrap: private foundation tfvars")
    modes = value.add_mutually_exclusive_group()
    modes.add_argument("--create-new", action="store_true", help="state-bootstrap: initialize foundation inputs from arguments and preview creation")
    value.add_argument("--encryption", choices=["sse-s3", "managed-kms", "existing-kms"], help="--create-new: bucket encryption (default: sse-s3)")
    value.add_argument("--project-name", help="--create-new: foundation IAM policy name prefix")
    modes.add_argument("--use-existing", action="store_true", help="state-bootstrap: prepare a backend file for an external S3 bucket")
    value.add_argument("--bucket", help="state-bootstrap: S3 bucket name for --use-existing or --create-new")
    value.add_argument("--state-key", help="state-bootstrap: exact S3 object key for the selected environment")
    value.add_argument("--bucket-region", help="--use-existing: bucket region (defaults to inventory AWS region)")
    value.add_argument("--kms-key-id", help="state-bootstrap: ARN of an existing KMS key")
    modes.add_argument("--retire", action="store_true", help="state-bootstrap: preview retirement from local foundation state")
    modes.add_argument("--init-config", action="store_true", help="state-bootstrap: create private bootstrap.tfvars if missing, then exit")
    modes.add_argument("--export-only", action="store_true", help="state-bootstrap: write the selected backend from the selected foundation state")
    value.add_argument("--confirm")
    value.add_argument("--adopt-demo-secret-version", metavar="AWSCURRENT_VERSION_ID",
                       help="AWS dev/test deploy/up: transfer this exact existing standard demo DB version to CLI management")
    value.add_argument("--retain-backups", action="store_true",
                       help="AWS dev/test destroy: snapshot standard PVCs and keep the CNPG bucket and demo DB secret")
    value.add_argument("--kubeconfig-file", help="Explicit shared config target for connect only")
    value.add_argument("--check-inputs", action="store_true", help="Preflight: check kind deployment tools and render the selected Git revision, or inspect AWS tfvars and backend inputs")
    value.add_argument("--verbose", action="store_true", help="Show AWS read-only calls and timings, or kind verification poll commands")
    value.add_argument("--dry-run", action="store_true", help="Read config and print phases; invoke no tools and write no files")
    return value


def configure(args, local_only=False):
    require(args.config.expanduser().is_file(), f"Inventory missing at {args.config}. Run init-config or specify --config FILE")
    env = environment(args.config, args.env, for_destroy=args.command == "destroy")
    catalog, args.root_manifest = delivery_target(env)
    args.aws_target = standard_aws_target(args.env, env, catalog, args.root_manifest) if env["driver"] == "aws" else None
    require(not args.check_inputs or args.command == "preflight", "--check-inputs is only valid for preflight")
    require(not args.retain_backups or (args.aws_target is not None and args.command == "destroy"),
            "--retain-backups applies only to personal AWS dev/test destroy")
    if args.adopt_demo_secret_version is not None:
        require(args.aws_target is not None and args.command in ("deploy", "up")
                and re.fullmatch(r"[A-Za-z0-9-]{32,64}", args.adopt_demo_secret_version),
                "--adopt-demo-secret-version requires AWS dev/test deploy/up and a valid version ID")
    if local_only:
        require(env["driver"] == "kind", "local.py only accepts kind environments; use cli.py show to inspect AWS configuration")
    if env["driver"] == "aws":
        if args.command in ("preflight", "deploy", "up"):
            require(env["argocd"]["namespace"] == "argocd", "AWS root requires the argocd namespace")
        require(args.command == "show" or args.aws_target is not None,
                "AWS preflight and lifecycle commands require a standard personal dev or test Terraform root")
        require(args.command in ("show", "preflight", "plan", "create", "up", "deploy", "destroy", "state-bootstrap")
                or (args.command == "verify" and (args.app or args.all_apps)),
                "Supported AWS operations: show/preflight/plan/create/up/deploy/destroy and verify --app/--all-apps on personal dev/test")
        require(args.confirm is None or args.command in ("create", "up", "destroy", "state-bootstrap"), "AWS --confirm applies to create, up, destroy or state-bootstrap")
        require(args.timeout is None or args.command == "verify", "AWS --timeout applies only to application verification")
        require(not any(getattr(args, key) is not None for key in ("cluster", "repo_url", "revision", "http_port", "https_port", "node_image", "argocd_manifest", "kubeconfig_file")), "AWS inspection does not accept kind command overrides")
        return env
    if args.command == "state-bootstrap":
        reason = ("No --env supplied; defaulted to 'local'." if args.env_defaulted
                  else f"Selected environment {args.env!r} uses the kind driver.")
        if args.use_existing:
            from aws_state_bootstrap import external_hint
            raise OpsError(f"{reason} state-bootstrap requires an AWS environment.\n"
                           + external_hint(args, "aws-dev", "dev"))
        retry = cli_hint("state-bootstrap", "aws-dev", args.config)
        if args.bootstrap_vars:
            retry.extend(["--bootstrap-vars", str(args.bootstrap_vars.expanduser().resolve())])
        for flag in ("init_config", "export_only", "retire", "create_new", "dry_run", "verbose"):
            if getattr(args, flag):
                retry.append("--" + flag.replace("_", "-"))
        for key in ("bucket", "state_key", "bucket_region", "kms_key_id", "encryption", "project_name"):
            if getattr(args, key) is not None:
                retry.extend(["--" + key.replace("_", "-"), getattr(args, key)])
        raise OpsError(f"{reason} state-bootstrap requires an AWS environment. Example: {shlex.join(retry)}")
    supplied = vars(args).copy()
    cluster_override = args.cluster
    require(args.command != "plan", "plan requires an AWS environment")
    for argument, section, key in (("cluster", "kind", "cluster"), ("node_image", "kind", "node_image"),
                                   ("http_port", "kind", "http_port"), ("https_port", "kind", "https_port"),
                                   ("repo_url", "gitops", "repository"), ("revision", "gitops", "revision"),
                                   ("argocd_manifest", "argocd", "manifest")):
        if getattr(args, argument) is not None:
            env[section][key] = getattr(args, argument)
    if args.timeout is not None:
        env["timeout"] = args.timeout
    validate_environment(env)
    args.cluster = env["kind"]["cluster"]
    args.node_image = env["kind"]["node_image"]
    args.http_port = env["kind"]["http_port"]
    args.https_port = env["kind"]["https_port"]
    args.delivery_environment = env["delivery_environment"]
    args.repo_url = env["gitops"]["repository"]
    args.revision = env["gitops"].get("revision")
    args.root_application = env["gitops"]["root_application"]
    args.parameters = env["gitops"].get("parameters", {})
    args.argocd_namespace = env["argocd"]["namespace"]
    args.argocd_manifest = env["argocd"]["manifest"]
    args.timeout = env.get("timeout", 900)
    require(not args.kubeconfig_file or args.command == "connect", "--kubeconfig-file is only valid for connect")
    if (args.command in ("deploy", "up") or args.check_inputs) and not args.revision:
        retry = cli_hint(args.command, args.env, args.config)
        for option in ("cluster", "repo_url", "timeout", "http_port", "https_port", "node_image", "argocd_manifest"):
            value = supplied[option]
            if value is not None:
                retry.extend(["--" + option.replace("_", "-"), str(value)])
        for flag in ("dry_run", "check_inputs", "verbose"):
            if getattr(args, flag):
                retry.append("--" + flag.replace("_", "-"))
        retry.extend(["--revision", "main"])
        raise KindInputError(
            f"Choose a GitOps revision for {args.env}/{args.command}. "
            "Use a branch (main), tag (v0.12.4), or full 40-character commit SHA available in the selected remote repository.\n"
            f"[info] To reuse a default, set environments.{args.env}.gitops.revision in {args.config.expanduser().resolve()}. "
            "--revision overrides that setting.\n[next] " + shlex.join(retry))
    if args.command in ("up", "install-argocd", "preflight"):
        require(args.argocd_namespace == "argocd", "Pinned bootstrap supports namespace argocd")
    if args.command == "destroy" and args.confirm != args.cluster:
        hint = cli_hint("destroy", args.env, args.config)
        if cluster_override:
            hint.extend(["--cluster", cluster_override])
        if args.dry_run:
            hint.append("--dry-run")
        hint.extend(["--confirm", args.cluster])
        raise KindInputError(
            f"Deletion of kind cluster {args.cluster!r} requires its exact name as confirmation. "
            f"No resources were deleted.\n[next] {shlex.join(hint)}")
    return env


def tools_for(command):
    if command in ("show",):
        return ()
    if command in ("deploy", "verify", "up", "doctor"):
        return ("kind", "kubectl", "git", "helm") + (("docker",) if command in ("up", "doctor") else ())
    if command == "create":
        return ("docker", "kind", "kubectl")
    if command in ("destroy", "connect"):
        return ("kind",)
    return ("kind", "kubectl")


def children_for(root, directory, args):
    children = local.render_children(root, directory)
    delivery_bindings(directory, args.delivery_environment, root, children)
    for child in children:
        source = child["spec"]["source"]
        if source.get("repoURL") == args.repo_url:
            require(source.get("targetRevision") == root["spec"]["source"]["targetRevision"],
                    "Same-repository child Application must track the root ref. Check the parent chart's Git parameter")
    return children


def deployment_inputs(args):
    with local.source(args) as (commit, directory):
        root = local.root_application(args, args.revision, directory)
        children = children_for(root, directory, args)
        local.check_remote(args, commit)
    return commit, root, children


def report_revision(args, commit):
    print(f"[target] requested_revision={args.revision} resolved_revision={commit}")
    if not COMMIT.fullmatch(args.revision):
        print("[info] Argo CD tracks this ref. Later changes may sync and prune resources without another deploy.")


def verify_deployed(driver, args, requested_revision):
    deployed = driver.deployed_root()["spec"]["source"]
    ref = deployed["targetRevision"]
    args.revision = requested_revision or ref
    if args.revision != ref:
        require(COMMIT.fullmatch(args.revision) and not COMMIT.fullmatch(ref),
                f"Deployed targetRevision is {ref}, requested {args.revision}. Verify never changes the root")
    with local.source(args) as (commit, directory):
        report_revision(args, commit)
        # A SHA assertion on a tracking root checks the snapshot without changing its ref.
        root = local.root_application(args, ref, directory)
        if "helm" in deployed:
            root["spec"]["source"]["helm"] = deepcopy(deployed["helm"])
        children = children_for(root, directory, args)
    driver.verify(root, children, commit)


def require_tools(command):
    missing = [tool for tool in tools_for(command) if shutil.which(tool) is None]
    require(not missing, "Missing tools: " + ", ".join(missing))


def kind_preflight(args, selection):
    report = {**selection, "cluster": args.cluster, "inputs_checked": False}
    if args.check_inputs:
        require_tools("up")
        with redirect_stdout(sys.stderr):
            commit, root, children = deployment_inputs(args)
        report.update(inputs_checked=True, requested_revision=args.revision, resolved_revision=commit,
                      root_application=root["metadata"]["name"],
                      child_applications=[child["metadata"]["name"] for child in children])
    print(json.dumps(report, indent=2))


def show_details(args, env, root_manifest):
    inventory = args.config.expanduser().resolve()
    paths = {"inventory": str(inventory)}
    if env["driver"] == "kind":
        paths["kubeconfig"] = str(private_path(args.cluster))
        return {"paths": paths, "cluster": args.cluster}
    from aws_preflight import cluster_name, deployment_inputs
    from aws_state import backend_path, lifecycle_directory
    tf = env["terraform"]
    variables = tf.get("variables_file")
    variables = (inventory.parent / Path(variables).expanduser()).resolve() if variables else None
    paths["variables_file"] = str(variables) if variables else None
    backend = tf["backend"]
    key = "state_file" if backend["type"] == "local" else "backend_config_file"
    paths[key] = str(backend_path(backend, inventory.parent))
    paths["kubeconfig"] = None
    details = {"paths": paths, "cluster": None}
    target = args.aws_target
    if target:
        catalog_entry = target.catalog["environments"][target.delivery_environment]
        source = load_yaml((ROOT / root_manifest).read_text())["spec"]["source"]
        https_url(source["repoURL"], "GitOps root source repository")
        details["stage"] = target.stage
        details["root_source"] = {
            "repository": source["repoURL"], "revision": source["targetRevision"], "path": source["path"],
        }
        details["standard_application"] = catalog_entry.get("application")
        details["standard_release_file"] = catalog_entry.get("release")
    if target and variables and variables.is_file():
        values = deployment_inputs(target.terraform_root, variables)
        aws = env["aws"]
        cluster = cluster_name(values, target.stage, aws["region"])
        details["cluster"] = cluster
        paths["kubeconfig"] = str(aws_private_path(aws["expected_account_id"], aws["region"], cluster))
        paths["lifecycle_directory"] = str(lifecycle_directory(aws["expected_account_id"], aws["region"], cluster))
    else:
        paths["kubeconfig_note"] = "Requires a standard AWS root and its personal variables_file"
    return details


def main(argv=None, local_only=False):
    args = parser().parse_args(argv)
    with ops_log.session(args.env, args.command, args.verbose):
        started = time.monotonic()
        status = dispatch(args, local_only)
        if args.aws_target and not args.dry_run and args.command != "show":
            preview = args.command in ("plan", "create", "up", "destroy") and args.confirm is None
            if args.command == "state-bootstrap":
                preview = args.confirm is None and not (args.init_config or args.export_only or args.use_existing)
            outcome = "preview completed" if preview else "completed"
            if status:
                outcome = "interrupted" if status == 130 else "failed"
            ops_log.event("result", f"{outcome} (exit {status}, {time.monotonic() - started:.1f}s)")
        return status


def init_environment_tfvars(tf, inventory, dry_run):
    from aws_preflight import local_file, read_inputs
    from aws_state import backend_path

    base = inventory.resolve().parent
    variables = local_file(tf.get("variables_file"), base)
    require(variables.resolve() not in (inventory.resolve(), backend_path(tf["backend"], base)),
            "Select distinct inventory, variables and backend paths")
    if dry_run:
        return variables

    if variables.exists():
        require(variables.is_file() and not variables.is_symlink(), f"Expected regular file at {variables}")
        created = False
    else:
        template = ROOT / tf["root"] / "terraform.tfvars.example"
        require(template.is_file(), f"Missing tfvars template: {template}")
        if variables.suffix == ".json":
            content = (json.dumps(read_inputs(template), indent=2) + "\n").encode()
            created = init_private_bytes(variables, content)
        else:
            created = init_private_file(variables, template)
    print(("Created environment tfvars: " if created else "Existing environment tfvars: ") + str(variables))
    print("Review the inventory and environment tfvars before deployment.")
    return variables


def init_config(args, local_only):
    inventory = args.config.expanduser().absolute()
    paths = {"inventory": str(inventory)}
    if not args.dry_run:
        created = init_inventory(inventory)
        print(("Created inventory: " if created else "Existing inventory: ") + str(inventory))
    if not args.env_defaulted:
        source = EXAMPLE_CONFIG if args.dry_run and not inventory.exists() else inventory
        env = environment(source, args.env)
        if env["driver"] == "aws":
            require(not local_only, "Use cli.py for AWS environments")
            paths["variables_file"] = str(init_environment_tfvars(env["terraform"], inventory, args.dry_run))
    if args.dry_run:
        print(json.dumps({**paths, "executed": False}))


def dispatch(args, local_only):
    requested_revision = args.revision
    app_checks = args.app is not None or args.all_apps
    app_timeout = args.timeout if args.timeout is not None else 120
    # configure() fills these from inventory. Repeat only explicit overrides in the handoff.
    verify_overrides = (("--cluster", args.cluster), ("--repo-url", args.repo_url), ("--timeout", args.timeout))
    args.aws_target = None
    try:
        require(not args.http or app_checks, "--http requires verify --app or --all-apps")
        if app_checks:
            require(args.command == "verify" and args.app != "", "Use verify --app NAME or verify --all-apps")
            require(app_timeout > 0, "Application --timeout must be positive")
            require(not any(value is not None for value in (args.confirm, args.http_port, args.https_port,
                        args.node_image, args.argocd_manifest, args.kubeconfig_file)),
                    "Application verification does not accept provisioning or connection file overrides")
        require(args.create_new or (args.encryption is None and args.project_name is None),
                "--encryption and --project-name require --create-new")
        require(not (args.create_new and args.bootstrap_vars), "Choose --create-new arguments or --bootstrap-vars FILE.")
        require(args.use_existing or args.bucket_region is None, "--bucket-region requires --use-existing")
        if args.create_new:
            require(args.bucket, "--create-new requires --bucket YOUR_BUCKET")
            require(bool(args.kms_key_id) == (args.encryption == "existing-kms"),
                    "To reuse a key, supply --encryption existing-kms and --kms-key-id YOUR_KEY_ARN.")
        external_inputs = (args.bucket, args.state_key, args.kms_key_id)
        require(args.create_new or args.use_existing or all(value is None for value in external_inputs),
                "Connection arguments require --create-new or --use-existing")
        require(not (args.use_existing and args.bootstrap_vars), "--use-existing does not use --bootstrap-vars")
        require(args.command == "state-bootstrap" or not (args.bootstrap_vars or args.export_only or args.init_config or args.retire or args.use_existing or args.create_new),
                "--bootstrap-vars, --init-config, --retire, --create-new, --use-existing and --export-only apply only to state-bootstrap")
        if args.command == "init-config":
            init_config(args, local_only)
            return 0
        env = configure(args, local_only)
        if app_checks:
            from app_verify import run
            return run(args, env, requested_revision, app_timeout)
        if env["driver"] == "aws" and not args.dry_run and args.command != "show":
            ops_log.event("target", f"inventory={args.config.expanduser().resolve()} region={env['aws']['region']} "
                          f"expected_account={env['aws']['expected_account_id']}")
        if args.command == "state-bootstrap":
            require(args.confirm is None or not (args.init_config or args.export_only or args.use_existing),
                    "--confirm cannot be combined with --init-config, --use-existing or --export-only")
            from aws_state_bootstrap import bootstrap
            if args.dry_run:
                bootstrap(args, env)
                return 0
            phase = "State bootstrap"
            if args.init_config:
                phase = "Initialize bootstrap configuration"
            elif args.use_existing:
                phase = "Prepare external S3 backend file"
            elif args.retire:
                phase = "Retire state foundation"
            elif args.export_only:
                phase = "Export backend"
            with ops_log.phase(phase):
                bootstrap(args, env)
            return 0
        selection = {"environment": args.env, "driver": env["driver"],
                     "delivery_environment": env["delivery_environment"], "gitops_root": args.root_manifest}
        if (args.aws_target and args.aws_target.stage == "dev" and env.get("database", {}).get("mode") == "none"
                and (args.dry_run or args.command == "show")):
            from aws_preflight import deployment_inputs as terraform_inputs, local_file
            from configuration import endpoint_manifest
            name = env["terraform"].get("variables_file")
            variables = local_file(name, args.config.expanduser().resolve().parent) if name else None
            if variables and variables.is_file():
                values = terraform_inputs(args.aws_target.terraform_root, variables)
                selection["gitops_root"] = endpoint_manifest(args.aws_target, "none", values.get("demo_endpoint_mode", "https"))
            else:
                selection["gitops_root_note"] = "Default profile shown. Personal tfvars select the applied endpoint."
        if env["driver"] == "aws" and args.command == "destroy":
            from aws_destroy import destroy, PHASES
            if args.dry_run:
                print(json.dumps({**selection, "command": "destroy", "retain_backups": args.retain_backups, "steps": PHASES if args.confirm else PHASES[:1], "executed": False}, indent=2))
            else:
                with ops_log.phase("Environment teardown" if args.confirm else "Teardown preview"):
                    destroy(args.aws_target, env, args.config, args.confirm, args.retain_backups)
            return 0
        if env["driver"] == "aws" and args.command in ("plan", "create", "up", "deploy"):
            from aws_deploy import CONNECTION_PHASES, deploy, deployment_phases
            if args.dry_run:
                from aws_provision import PHASES as provision_steps, APPLY
                steps = list(provision_steps) if args.command != "deploy" else []
                apply = args.command in ("create", "up") and args.confirm is not None
                if apply:
                    steps.append(APPLY)
                if apply or args.command == "deploy":
                    steps.extend(CONNECTION_PHASES)
                if args.command == "deploy" or (apply and args.command == "up"):
                    steps.extend(deployment_phases(env.get("database", {}).get("mode", "cnpg")))
                print(json.dumps({**selection, "command": args.command, "steps": steps, "executed": False}, indent=2))
            else:
                deploy(args.aws_target, env, args.config, args.adopt_demo_secret_version, operation=args.command, confirm=args.confirm)
            return 0
        if args.command == "preflight" and env["driver"] == "kind":
            if args.dry_run:
                steps = ["validate selected kind environment"]
                if args.check_inputs:
                    steps.extend(["check deployment tools", "resolve GitOps ref and fetch snapshot", "render root and validate child Applications"])
                print(json.dumps({**selection, "command": "preflight", "steps": steps, "executed": False}, indent=2))
            else:
                kind_preflight(args, selection)
            return 0
        if args.command == "show" or args.dry_run:
            if args.command == "show":
                selection.update(show_details(args, env, selection["gitops_root"]))
            print(json.dumps({**selection, "configuration": env, "command": args.command,
                              "steps": STEPS[args.command], "executed": False}, indent=2))
            return 0
        if args.command == "preflight":
            from aws_preflight import inspect
            with ops_log.phase("Personal input preflight" if args.check_inputs else "Repository example preflight"):
                report = inspect(args.aws_target, env, args.config, args.check_inputs)
            print(json.dumps(report, indent=2))
            return 0
        require_tools(args.command)
        driver = local.Driver(args)
        if args.command == "doctor":
            print("Required tools are installed; runtime/network readiness is checked during commands")
        elif args.command in ("up", "deploy"):
            commit, root, children = deployment_inputs(args)
            report_revision(args, commit)
            if args.command == "up":
                driver.create()
                driver.install()
                local.check_remote(args, commit)
            driver.deploy(root, children)
            if args.command == "deploy":
                meta = root["metadata"]
                print(f"[ok] {args.env}/deploy Applied Application {meta['namespace']}/{meta['name']} with targetRevision={args.revision}.")
                print(f"[info] {args.env}/deploy Argo CD reconciles in the background. Run verify to wait for readiness.")
                hint = cli_hint("verify", args.env, args.config) + ["--revision", args.revision]
                for option, value in verify_overrides:
                    if value is not None:
                        hint.extend([option, str(value)])
                print("[next] " + shlex.join(hint))
                return 0
            driver.verify(root, children, commit)
        elif args.command == "verify":
            verify_deployed(driver, args, requested_revision)
        elif args.command == "install-argocd":
            driver.install()
        else:
            getattr(driver, args.command)()
        if args.command in ("up", "create", "install-argocd", "status", "verify"):
            print(kubectl_hint(private_path(args.cluster), "kind-" + args.cluster))
            print("To use ordinary kubectl, explicitly connect: " + shlex.join(
                cli_hint("connect", args.env, args.config) + ["--cluster", args.cluster]))
        return 0
    except KindInputError as error:
        print("FAILED: " + str(error), file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        if args.aws_target and args.command in ("plan", "create", "up"):
            print("AWS provisioning interrupted. Rerun plan to inspect current state.", file=sys.stderr)
            return 130
        if args.aws_target and args.command == "destroy":
            print(f"Teardown of {args.env} interrupted. Check the next destroy preview before retrying.", file=sys.stderr)
            return 130
        raise
    except (OpsError, OSError, subprocess.SubprocessError, yaml.YAMLError, KeyError, TypeError, ValueError) as error:
        print("FAILED: " + str(error), file=sys.stderr)
        if isinstance(error, subprocess.CalledProcessError) and error.stderr:
            print(error.stderr, file=sys.stderr)
        if args.command != "preflight" and isinstance(args.cluster, str) and re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", args.cluster):
            path = local.connections.private_path(args.cluster)
            if path.is_file():
                print("Saved connection; debug with: " + shlex.join([
                    "kubectl", "--kubeconfig", str(path), "--context", "kind-" + args.cluster, "get", "nodes"]), file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
