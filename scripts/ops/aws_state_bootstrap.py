"""Provision a shared state foundation and publish one environment's backend file."""
import json
import os
from pathlib import Path
import subprocess
import tempfile

import ops_log
from aws_preflight import backend_type
from aws_state import backend_path
from configuration import ROOT, init_private_file, require


def publish(path, values):
    def literal(value):
        return json.dumps(value, ensure_ascii=False).replace("${", "$${").replace("%{", "%%{")

    content = "".join(f"{key} = {literal(value)}\n" for key, value in sorted(values.items()))
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent) as tmp:
        tmp.write(content.encode())
        tmp.flush()
        try:
            os.link(tmp.name, path)
            return "created"
        except FileExistsError:
            require(path.is_file() and path.read_bytes() == content.encode(),
                    f"Existing backend file differs at {path}. Review it or select another config_file.")
            return "reused"


def bootstrap(args, env):
    aws = env["aws"]
    account = aws["expected_account_id"]
    default_dir = Path.home() / ".local/state/startup-devops-baseline/state-bootstrap" / account / aws["region"]
    variables = (args.bootstrap_vars or default_dir / "bootstrap.tfvars").expanduser().absolute()
    state = variables.resolve().with_name("bootstrap.tfstate")
    root = ROOT / "infra/terraform/aws/state-bootstrap"
    require(variables.resolve() != state, "Select separate bootstrap variables and state files")
    backend = env["terraform"]["backend"]
    target = None
    if backend["type"] == "s3":
        target = backend_path(backend, args.config.expanduser().resolve().parent)
        require(target not in (variables.resolve(), state), "Select a separate environment backend file")
    else:
        require(args.init_config, "Select type: s3 and config_file for the destination environment")
    if args.dry_run:
        print(json.dumps({"environment": args.env, "command": "state-bootstrap", "executed": False,
                          "init_config": args.init_config, "bootstrap_vars": str(variables),
                          "export_only": args.export_only, "foundation_state": str(state),
                          "backend_config_file": str(target) if target else None}, indent=2))
        return
    if args.init_config:
        created = init_private_file(variables, root / "terraform.tfvars.example")
        print(("Created bootstrap configuration: " if created else "Existing bootstrap configuration: ") + str(variables))
        print("Review the bucket name, region and encryption before running state-bootstrap without --init-config.")
        return
    require(variables.is_file(), f"Missing bootstrap tfvars at {variables}. Run state-bootstrap with --init-config or supply --bootstrap-vars FILE.")
    ops_log.event("file", f"Selected foundation state: {state}")
    ops_log.event("file", f"Environment backend destination: {target}")
    if args.export_only:
        require(state.is_file(), f"Foundation state missing at {state}")
    require(backend_type(root) == "local",
            "This command uses local foundation state. Reopen remote foundation state with its native backend.")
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
        settings["TF_DATA_DIR"] = directory
        ops_log.invoke(subprocess.run, terraform + ["init", "-input=false", f"-backend-config=path={state}"], env=settings, check=True)
        if state.is_file() and not args.export_only:
            previous = json.loads(ops_log.invoke(subprocess.check_output, terraform + ["output", "-json"], env=settings, stderr=subprocess.PIPE))
            previous_account = previous.get("foundation_account_id", {}).get("value")
            require(previous_account in (None, account), "Existing foundation belongs to another account")
        if not args.export_only:
            # Native apply displays its plan and prompts before changing AWS.
            ops_log.invoke(subprocess.run, terraform + ["apply", f"-var-file={variables}", f"-var=expected_account_id={account}"],
                           env=settings, check=True)
        outputs = json.loads(ops_log.invoke(subprocess.check_output, terraform + ["output", "-json"], env=settings, stderr=subprocess.PIPE))
    require(outputs.get("foundation_account_id", {}).get("value") == account,
            "Foundation account differs or is missing. Verify the foundation and refresh its outputs.")
    values = outputs["backend_configuration"]["value"][args.aws_target.stage]
    status = publish(target, dict(values, allowed_account_ids=[account]))
    ops_log.event("file", f"Backend {status} for {args.env}: {target}")
