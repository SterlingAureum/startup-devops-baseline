"""Provision a shared state foundation and publish one environment's backend file."""
import json
import os
from pathlib import Path
import shutil
import shlex
import subprocess
import tempfile

import ops_log
from aws_preflight import backend_type
from aws_state import backend_path
from configuration import OpsError, cli_hint, ROOT, init_private_bytes, init_private_file, require


def backend_bytes(values):
    def literal(value):
        return json.dumps(value, ensure_ascii=False).replace("${", "$${").replace("%{", "%%{")

    content = "".join(f"{key} = {literal(value)}\n" for key, value in sorted(values.items()))
    return content.encode()


def check_existing(path, content):
    require(path.is_file() and path.read_bytes() == content,
            f"Backend export conflicts with {path}. Keep the existing file and select an unused config_file in the inventory. "
            "For an already applied foundation, rerun state-bootstrap with --export-only.")


def publish(path, values, *, external=False):
    content = backend_bytes(values)
    if init_private_bytes(path, content):
        return "created"
    if external:
        require(path.read_bytes() == content, f"Backend file differs: {path}. Review it or select another config_file.")
    else:
        check_existing(path, content)
    return "reused"


def external_hint(args, environment, stage):
    template = cli_hint("state-bootstrap", environment, args.config) + ["--use-existing"]
    if args.dry_run:
        template.append("--dry-run")
    if args.verbose:
        template.append("--verbose")
    command = template + ["--bucket", args.bucket or "YOUR_BUCKET",
                          "--state-key", args.state_key or f"environments/{stage}/terraform.tfstate"]
    for flag, value in (("--bucket-region", args.bucket_region), ("--kms-key-id", args.kms_key_id)):
        if value:
            command.extend([flag, value])
    return ("Example (edit the environment, bucket and key; use the original key for existing state):\n"
            + shlex.join(command) + "\nEditable template:\n" + shlex.join(template))


def external_backend(args, env, target):
    options = (args.bucket, args.state_key, args.bucket_region, args.kms_key_id)
    template = all(value is None for value in options)
    if not template:
        if not args.bucket or not args.state_key:
            missing = " and ".join(flag for flag, value in (("--bucket", args.bucket), ("--state-key", args.state_key)) if not value)
            raise OpsError(f"Missing {missing}.\n" + external_hint(args, args.env, args.aws_target.stage))
        require(all(value.strip() and all(ord(c) >= 32 for c in value) for value in options if value is not None),
                "Backend arguments must be nonempty and contain no control characters.")
    if args.dry_run:
        print(json.dumps({"environment": args.env, "command": "state-bootstrap", "use_existing": True,
                          "executed": False, "template": template, "backend_config_file": str(target)}, indent=2))
        return
    if template:
        source = ROOT / "infra/terraform/aws/backend-config" / f"{args.aws_target.stage}.s3.tfbackend.example"
        created = init_private_file(target, source)
        status = "Created template" if created else "Existing backend file"
        print(f"{status}: {target}. Review bucket, key, region, allowed account and encryption before use.")
        return
    aws = env["aws"]
    values = {
        "bucket": args.bucket,
        "key": args.state_key,
        "region": args.bucket_region or aws["region"],
        "encrypt": True,
        "use_lockfile": True,
        "allowed_account_ids": [aws["expected_account_id"]],
    }
    if args.kms_key_id:
        values["kms_key_id"] = args.kms_key_id
    status = publish(target, values, external=True)
    ops_log.event("file", f"Backend {status} for {args.env}: {target}. AWS access has not been checked.")


def bootstrap(args, env):
    aws = env["aws"]
    account = aws["expected_account_id"]
    default_dir = Path.home() / ".local/state/startup-devops-baseline/state-bootstrap" / account / aws["region"]
    variables = (args.bootstrap_vars or default_dir / "bootstrap.tfvars").expanduser().absolute()
    state = variables.resolve().with_name("bootstrap.tfstate")
    root = ROOT / "infra/terraform/aws/state-bootstrap"
    require(variables.resolve() != state, "Select separate bootstrap variables and state files")
    remote = state.with_name("bootstrap.s3.tfbackend")
    backend = env["terraform"]["backend"]
    target = None
    if backend["type"] == "s3":
        target = backend_path(backend, args.config.expanduser().resolve().parent)
        require(target not in (variables.resolve(), state, remote.resolve()), "Select a separate environment backend file")
    else:
        require(args.init_config or args.retire, "Select type: s3 and config_file for the destination environment")
    if args.use_existing:
        config = args.config.expanduser().resolve()
        inputs = env["terraform"].get("variables_file")
        require(target != config and (not inputs or target != (config.parent / Path(inputs).expanduser()).resolve()),
                "Select a backend config_file separate from the inventory and environment tfvars.")
        external_backend(args, env, target)
        return
    use_remote = os.path.lexists(remote)
    require(not use_remote or remote.is_file(), f"Invalid foundation backend file: {remote}")
    require(not (use_remote and args.retire), "Migrate bootstrap state to local before retirement.")
    if args.dry_run:
        print(json.dumps({"environment": args.env, "command": "state-bootstrap", "executed": False,
                          "init_config": args.init_config, "create_new": args.create_new, "bootstrap_vars": str(variables),
                          "export_only": args.export_only, "retire": args.retire, "foundation_state": str(remote if use_remote else state),
                          "backend_config_file": str(target) if target else None}, indent=2))
        return
    if args.init_config:
        created = init_private_file(variables, root / "terraform.tfvars.example")
        print(("Created bootstrap configuration: " if created else "Existing bootstrap configuration: ") + str(variables))
        if target and target.exists():
            print(f"Backend destination already exists: {target}. For a new foundation select an unused config_file.")
        print("Review the bucket name, region and encryption before running state-bootstrap without --init-config.")
        return
    if args.create_new:
        values = {"state_bucket_name": args.bucket, "aws_region": aws["region"],
                  "state_encryption": args.encryption or "sse-s3"}
        if args.kms_key_id:
            values["existing_kms_key_arn"] = args.kms_key_id
        if args.project_name is not None:
            values["project_name"] = args.project_name
        if args.state_key is not None:
            values["state_key_overrides"] = {args.aws_target.stage: args.state_key}
        content = backend_bytes(values)
        require(variables.exists() or not (state.exists() or use_remote or target.exists()),
                f"Existing foundation state or backend file found. Review the original inputs before creating {variables}.")
        if init_private_bytes(variables, content):
            print(f"Saved foundation inputs: {variables}")
        else:
            require(variables.read_bytes() == content,
                    f"Existing foundation inputs differ at {variables}. Review the file and use file mode, or archive the unused inputs before retrying.")
    require(variables.is_file(), f"Missing bootstrap tfvars at {variables}. Run state-bootstrap with --init-config or supply --bootstrap-vars FILE.")
    ops_log.event("file", f"Selected foundation backend: {remote if use_remote else state}")
    if args.retire:
        require(state.is_file(), f"Foundation state missing at {state}")
    else:
        ops_log.event("file", f"Environment backend destination: {target}")
        if args.export_only:
            require(use_remote or state.is_file(), f"Foundation state missing at {state}")
        if target.exists() and not args.export_only:
            require(use_remote or state.is_file(), f"Backend destination already exists: {target}. For a new foundation select an unused config_file.")
            require(target.is_file(), f"Expected a backend file at {target}")
        target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=target.parent):
            pass  # Verify that private export files can be created before Terraform runs.
    require(backend_type(root) == "local",
            "Use a checkout with the default local declaration. The CLI selects S3 via bootstrap.s3.tfbackend.")
    settings = dict(os.environ, TF_WORKSPACE="default")
    if aws.get("profile"):
        settings["AWS_PROFILE"] = aws["profile"]
    require(not any(v for k, v in settings.items() if k.startswith("TF_CLI_ARGS")),
            "Unset TF_CLI_ARGS overrides before running state-bootstrap")
    if aws.get("role_arn") and not args.export_only:
        caller = ops_log.invoke(subprocess.check_output, ["aws", "sts", "get-caller-identity", "--output", "json"], env=settings, stderr=subprocess.PIPE)
        role = aws["role_arn"].rsplit("/", 1)[-1]
        require(json.loads(caller)["Arn"].startswith(f"arn:aws:sts::{account}:assumed-role/{role}/"),
                "Select credentials for the configured operator role")
    terraform = ["terraform", f"-chdir={root}"]
    with tempfile.TemporaryDirectory() as directory:
        if use_remote or args.retire:
            work = Path(directory) / "root"
            work.mkdir()
            for source in [*root.glob("*.tf"), *root.glob("*.tf.json"), root / ".terraform.lock.hcl"]:
                if source.is_file():
                    shutil.copyfile(source, work / source.name)
            if use_remote:
                shutil.copyfile(root / "s3_override.tf.example", work / "s3_override.tf")
            else:
                shutil.copyfile(root / "retire_override.tf.example", work / "retire_override.tf")
            terraform = ["terraform", f"-chdir={work}"]
        settings["TF_DATA_DIR"] = directory
        ops_log.invoke(subprocess.run, terraform + ["init", "-input=false", "-backend-config=" + (str(remote) if use_remote else f"path={state}")], env=settings, check=True)
        if args.retire:
            from aws_state_retire import retire
            retire(args, terraform, settings, variables, account, aws["region"], directory)
            return
        if use_remote or (state.is_file() and not args.export_only):
            previous = json.loads(ops_log.invoke(subprocess.check_output, terraform + ["output", "-json"], env=settings, stderr=subprocess.PIPE))
            previous_account = previous.get("foundation_account_id", {}).get("value")
            if use_remote:
                require(previous_account == account and previous.get("state_bucket_name", {}).get("value"),
                        "Expected migrated bootstrap state at the selected S3 backend. Verify account and key.")
                if state.is_file():
                    local = json.loads(state.read_text())
                    require(not any(r.get("mode") == "managed" and r.get("instances") for r in local["resources"]),
                            f"Both backends contain managed state. Verify the migration and archive {state}.")
            require(previous_account in (None, account), "Existing foundation belongs to another account")
        if not args.export_only:
            inputs = [f"-var-file={variables}", f"-var=expected_account_id={account}"]
            plan = str(Path(directory) / "bootstrap.tfplan")
            ops_log.invoke(subprocess.run, terraform + ["plan", "-input=false", *inputs, "-out=" + plan],
                           env=dict(settings, TF_IN_AUTOMATION="1"), check=True)
            raw = ops_log.invoke(subprocess.check_output, terraform + ["show", "-json", plan], env=settings)
            planned = json.loads(raw)
            bucket = planned["variables"]["state_bucket_name"]["value"]
            if use_remote:
                require(previous["state_bucket_name"]["value"] == bucket,
                        "Remote foundation bucket differs from bootstrap tfvars.")
            if target.exists():
                changes = planned["output_changes"]["backend_configuration"]
                stage = args.aws_target.stage
                values = (changes.get("after") or {}).get(stage)
                unknown = changes.get("after_unknown", False)
                if isinstance(unknown, dict):
                    unknown = unknown.get(stage, False)
                require(isinstance(values, dict) and not unknown,
                        f"Backend output is not fully known before apply. Select an unused config_file instead of {target}.")
                check_existing(target, backend_bytes(dict(values, allowed_account_ids=[account])))
            if args.confirm is None:
                command = cli_hint("state-bootstrap", args.env, args.config)
                if args.create_new:
                    command.extend(["--create-new", "--bucket", args.bucket])
                    for key in ("encryption", "kms_key_id", "project_name", "state_key"):
                        if getattr(args, key) is not None:
                            command.extend(["--" + key.replace("_", "-"), getattr(args, key)])
                if args.bootstrap_vars:
                    command.extend(["--bootstrap-vars", str(variables)])
                command.extend(["--confirm", bucket])
                print("Preview complete. To generate and apply a fresh plan, run:")
                print("[next] " + shlex.join(command))
                return
            require(args.confirm == bucket, f"Expected --confirm {bucket} for this state bucket.")
            ops_log.invoke(subprocess.run, terraform + ["apply", "-input=false", plan], env=settings, check=True)
        outputs = json.loads(ops_log.invoke(subprocess.check_output, terraform + ["output", "-json"], env=settings, stderr=subprocess.PIPE))
    require(outputs.get("foundation_account_id", {}).get("value") == account,
            "Foundation account differs or is missing. Verify the foundation and refresh its outputs.")
    values = outputs["backend_configuration"]["value"][args.aws_target.stage]
    status = publish(target, dict(values, allowed_account_ids=[account]))
    ops_log.event("file", f"Backend {status} for {args.env}: {target}")
