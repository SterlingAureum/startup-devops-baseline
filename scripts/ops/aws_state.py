"""Select one Terraform backend and inspect its current snapshot without migrating it."""
import json
from pathlib import Path
import re

import ops_log

from aws_database import BUCKET, SECRET, DURABLE, DATABASE_MOVES, original
from configuration import ROOT, OpsError, require


def lifecycle_directory(account, region, cluster):
    return Path.home() / ".local/state/startup-devops-baseline" / account / region / cluster


def backend_path(settings, base):
    key = "path" if settings["type"] == "local" else "config_file"
    return (base / Path(settings[key]).expanduser()).resolve()


def init_argument(settings, base):
    path = backend_path(settings, base)
    value = f"path={path}" if settings["type"] == "local" else str(path)
    return "-backend-config=" + value


def initialize_backend(run, terraform, tfenv, root, backend, base):
    # With a fresh TF_DATA_DIR, init can attempt to copy old local state into S3.
    if backend["type"] == "s3" and ((root / "terraform.tfstate").exists() or
                                    any((root / "terraform.tfstate.d").glob("*/terraform.tfstate"))):
        raise OpsError(f"Local state exists in {root}. Review it before initializing S3")
    if backend["type"] == "local":
        backend_path(backend, base).parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        run(terraform + ["init", "-input=false", "-reconfigure", init_argument(backend, base)], tfenv)
    except OpsError as error:
        if backend["type"] != "s3":
            raise
        raise OpsError(f"{error}\nCheck the S3 backend file, region and credentials. "
                       "For a new state bucket, run state-bootstrap first.") from error

    if backend["type"] == "s3" and tfenv.get("TF_DATA_DIR"):
        location = initialized_s3(tfenv["TF_DATA_DIR"])
        if location:
            ops_log.event("backend", f"Initialized {location}")


def initialized_s3(data_dir):
    # Terraform metadata can include credentials. Select only public backend identifiers.
    try:
        config = json.loads((Path(data_dir) / "terraform.tfstate").read_text())["backend"]["config"]
        address = f"s3://{config['bucket']}/{config['key']}"
        key = config.get("kms_key_id")
    except (OSError, KeyError, TypeError, ValueError):
        return None
    return address + (f" (configured KMS key: {key})" if key else "")


def backend_summary(backend, base, data_dir):
    path = backend_path(backend, base)
    if backend["type"] == "local":
        return f"Local state path: {path}"
    location = initialized_s3(data_dir)
    if location is None:
        return f"Shared S3 backend retained. See backend configuration: {path}"
    return (f"Shared state backend retained: {location}. "
            "Foundation ownership and account-wide residual resources were not checked.")


def snapshot(raw, stage, cluster, account, region, *, pulled=False):
    try:
        state = json.loads(raw)
    except (ValueError, UnicodeError) as error:
        raise OpsError("Invalid JSON in selected Terraform state") from error
    # Terraform can serialize a missing remote snapshot as a pristine v4 state.
    if (pulled and isinstance(state, dict) and state.get("version") == 4 and state.get("lineage") == ""
            and type(state.get("serial")) is int and state["serial"] == 0
            and state.get("resources") == [] and state.get("outputs") == {}):
        return {"status": "absent"}
    require(isinstance(state, dict) and state.get("version") == 4
            and isinstance(state.get("lineage"), str)
            and re.fullmatch(r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}", state["lineage"])
            and type(state.get("serial")) is int and state["serial"] >= 0
            and isinstance(state.get("resources"), list) and isinstance(state.get("outputs"), dict),
            "Expected a Terraform state snapshot with lineage and serial at the selected address")
    outputs = state["outputs"]
    for key, expected in (("environment_name", stage), ("cluster_name", cluster), ("eks_cluster_name", cluster)):
        if key in outputs:
            require(outputs[key]["value"] == expected, f"Selected state output {key} differs from {expected}")
    count = 0
    for resource in state["resources"]:
        if resource["mode"] != "managed":
            continue
        count += len(resource["instances"])
        for instance in resource["instances"]:
            attrs = instance["attributes"]
            if resource["type"] == "aws_eks_cluster":
                require(attrs.get("arn") == f"arn:aws:eks:{region}:{account}:cluster/{cluster}",
                        "State EKS ARN differs from selected account, region or cluster")
            if resource["type"] == "aws_vpc":
                require(attrs.get("owner_id") == account and attrs.get("tags", {}).get("Name") == cluster + "-vpc",
                        "State VPC owner or name differs from the selected target")
    result = {"status": "existing", "lineage": state["lineage"], "serial": state["serial"], "managed_instances": count}
    profile = outputs.get("database_mode", {}).get("value")
    if stage in ("dev", "test") and count:
        bucket = f"{cluster}-{account}-{region}-cnpg".lower()
        storage = set()
        runtime = False
        cluster_mode = None
        for resource in state["resources"]:
            if resource["mode"] != "managed":
                continue
            raw = ".".join((resource.get("module", ""), resource["type"], resource.get("name", "")))
            addr = original(raw)
            if raw in DATABASE_MOVES and resource["instances"]:
                result["legacy_database_addresses"] = True
            for instance in resource["instances"]:
                attrs = instance["attributes"]
                if addr in DURABLE:
                    require("index_key" not in instance and not instance.get("deposed") and addr not in storage,
                            "Unexpected duplicate or indexed database storage in selected state")
                    storage.add(addr)
                    if addr == BUCKET:
                        require(attrs.get("id") == bucket,
                                "Retained database bucket differs from the selected target")
                    elif addr != SECRET:
                        require(attrs.get("bucket") == bucket, "Retained bucket configuration belongs to another bucket")
                    else:
                        require(attrs.get("name") == cluster + "/demo-api/postgresql" and
                                (attrs.get("arn") or "").startswith(f"arn:aws:secretsmanager:{region}:{account}:secret:"),
                                "Retained database secret differs from the selected target")
                        result["database_secret_arn"] = attrs["arn"]
                elif addr in DATABASE_MOVES:
                    runtime = True
                if resource["type"] == "aws_eks_cluster":
                    tags = attrs.get("tags") or {}
                    cluster_mode = tags.get("BaselineDatabaseMode", "cnpg")
                    if tags.get("BaselineDevCreationPlan"):
                        result["cluster_creation_marker"] = tags["BaselineDevCreationPlan"]
        if cluster_mode:
            result["cluster_database_mode"] = cluster_mode
        result.update(database_storage=sorted(storage), retained_only=len(storage) == count)
        # Interrupted apply can leave stale outputs. A live CNPG tag or its IAM resources
        # always wins over a stale 'none' when deciding whether removal would be safe.
        if runtime or cluster_mode == "cnpg":
            profile = "cnpg"
        elif cluster_mode:
            profile = cluster_mode
        elif profile is None and storage:
            profile = "cnpg"
    if profile is not None:
        require(profile in ("cnpg", "none"), "Unrecognized database mode in Terraform state")
        result["database_mode"] = profile
    return result


def local_snapshot(path, stage, cluster, account, region):
    try:
        return snapshot(path.read_bytes(), stage, cluster, account, region)
    except FileNotFoundError:
        return {"status": "absent"}


def check_selected_state(g, report, operation, *, pull=None):
    local = report["declared_backend"] == "local"
    address = report["state_address"] if local else report["backend_config_file"]
    label = "state" if local else "backend file"
    print(f"Environment {report['environment']} | account {report['expected_account_id']} | "
          f"{report['region']} | cluster {g.context} | {label} {address}", flush=True)
    target = (report["stage"], g.context, report["expected_account_id"], report["region"])
    if local:
        result = local_snapshot(Path(address), *target)
    else:
        raw = pull()
        result = snapshot(raw, *target, pulled=True) if raw != "" else {"status": "absent"}
    if not local and not result.get("managed_instances"):
        previous = Path.home() / ".local/state/startup-devops-baseline" / ("aws-" + report["stage"]) / "terraform.tfstate"
        prior = local_snapshot(previous, *target)
        if prior.get("managed_instances") and prior["lineage"] != result.get("lineage"):
            raise OpsError(f"Empty S3 destination with managed local state at {previous}. "
                           "Migrate the existing state explicitly before provisioning.")
    print("Terraform state:", json.dumps(result), flush=True)
    mode = report.get("database_mode", "cnpg")
    if operation != "destroy" and mode == "none" and result.get("database_mode") == "cnpg":
        require(not result.get("managed_instances") or result.get("retained_only"),
                "Existing state uses database.mode=cnpg. Removing an installed database is unsupported.")
    if operation == "deploy" and result.get("database_mode") == "none" and mode == "cnpg":
        raise OpsError("Run plan then up to provision CNPG infrastructure before deploy")
    if result.get("retained_only") and operation in ("plan", "create", "up"):
        print("Rebuilding with retained database storage in the selected state.", flush=True)
    provisioning = operation in ("plan", "create", "up")
    if result["status"] == "absent" or (provisioning and result["managed_instances"] == 0):
        root = ROOT / report["terraform_root"]
        # A private state may remain under the retired execution directory.
        roots = [root, root.with_name("dev-no-database")] if report["stage"] == "dev" else [root]
        for directory in roots:
            former_default = directory / "terraform.tfstate"
            if former_default != Path(address) and former_default.exists():
                raise OpsError(f"Selected state has no managed resources but {former_default} exists. Review that state before provisioning")
        require(provisioning, "Selected state is absent. Check its address before " + operation)
        clusters = json.loads(g.aws("eks", "list-clusters"))["clusters"]
        require(g.context not in clusters, "EKS already exists without selected state. Locate its original state")
        vpcs = json.loads(g.aws("ec2", "describe-vpcs", "--filters", "Name=tag:Name,Values=" + g.context + "-vpc"))["Vpcs"]
        require(not vpcs, "VPC already exists without selected state. Locate its original state")
    return result
