"""Retire a dedicated foundation using a checked, local-backend destroy plan."""
import json
from pathlib import Path
import shlex
import subprocess

import ops_log
from configuration import cli_hint, require


BUCKET_SETTINGS = {
    "aws_s3_bucket_ownership_controls", "aws_s3_bucket_public_access_block",
    "aws_s3_bucket_versioning", "aws_s3_bucket_server_side_encryption_configuration",
    "aws_s3_bucket_policy",
}


def retire(args, terraform, settings, variables, account, region, directory):
    def read(command):
        return json.loads(ops_log.invoke(subprocess.check_output, command, env=settings))

    outputs = read(terraform + ["output", "-json"])
    require(outputs.get("foundation_account_id", {}).get("value") == account,
            "Retirement requires foundation outputs for the selected account.")
    bucket = outputs["state_bucket_name"]["value"]
    arn = outputs["state_bucket_arn"]["value"]
    policies = outputs["root_state_access_policy_arns"]["value"]
    key = outputs["state_kms_key_arn"].get("value") if "state_kms_key_arn" in outputs else None
    plan = str(Path(directory) / "retire.tfplan")
    ops_log.invoke(subprocess.run, terraform + ["plan", "-destroy", "-input=false", "-lock-timeout=60s",
                   f"-var-file={variables}", f"-var=expected_account_id={account}", "-out=" + plan],
                   env=dict(settings, TF_IN_AUTOMATION="1"), check=True)
    result = read(terraform + ["show", "-json", plan])
    inputs = result["variables"]
    require(inputs["state_bucket_name"]["value"] == bucket and inputs["aws_region"]["value"] == region,
            "Bootstrap tfvars, selected region and state must identify the same foundation.")

    def aws(*command):
        return read(["aws", "--region", region, *command, "--output", "json"])

    managed_key = False
    found_bucket = False
    for resource in result.get("resource_changes", []):
        if resource["mode"] == "data":
            continue
        change = resource["change"]
        before = change["before"]
        kind = resource["type"]
        require(change["actions"] == ["delete"] and not resource.get("module_address"),
                "Unexpected managed action in foundation destroy plan.")
        if kind == "aws_s3_bucket":
            valid = before["id"] == bucket and before["arn"] == arn
            found_bucket = valid
        elif kind in BUCKET_SETTINGS:
            valid = before["bucket"] == bucket
        elif kind == "aws_iam_policy":
            valid = before["arn"] == policies.get(resource.get("index"))
            if valid:
                policy = aws("iam", "get-policy", "--policy-arn", before["arn"])["Policy"]
                require(policy["AttachmentCount"] == 0 and policy["PermissionsBoundaryUsageCount"] == 0,
                        f"Policy is in use: {before['arn']}")
        elif kind == "aws_kms_key":
            valid = before["arn"] == key and inputs["state_encryption"]["value"] == "managed-kms"
            managed_key = valid
        elif kind == "aws_kms_alias":
            valid = before["name"] == outputs.get("state_kms_alias", {}).get("value")
        else:
            valid = False
        require(valid, f"Unexpected resource in retirement plan: {resource['address']}")
    require(found_bucket, "Managed foundation bucket missing from destroy plan. Inspect local state.")
    listing = aws("s3api", "list-object-versions", "--bucket", bucket, "--expected-bucket-owner", account,
                  "--no-paginate")
    objects = listing.get("Versions", []) + listing.get("DeleteMarkers", [])
    require(not objects and listing.get("IsTruncated") is False,
            f"Bucket contains state, versions or delete markers. Inspect s3://{bucket}; "
            f"first listed key: {objects[0]['Key'] if objects else '(more results)'}.")
    uploads = aws("s3api", "list-multipart-uploads", "--bucket", bucket, "--expected-bucket-owner", account,
                  "--no-paginate")
    require(not uploads.get("Uploads") and uploads.get("IsTruncated") is False, "Bucket has multipart uploads.")
    if args.confirm is None:
        command = cli_hint("state-bootstrap", args.env, args.config) + ["--retire"]
        if args.bootstrap_vars:
            command += ["--bootstrap-vars", str(variables)]
        print("[next] " + shlex.join(command + ["--confirm", bucket]))
        return
    require(args.confirm == bucket, f"Expected --confirm {bucket} for retirement.")
    ops_log.invoke(subprocess.run, terraform + ["apply", "-input=false", "-lock-timeout=60s", plan],
                   env=settings, check=True)
    print(f"Foundation retired: {bucket}. Private local files retained.")
    if managed_key:
        print(f"Managed KMS key scheduled for deletion: {key}")
