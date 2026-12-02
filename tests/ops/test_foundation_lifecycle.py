import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

import yaml

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts/ops"))
import cli


class FoundationLifecycleTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.base = Path(directory.name)
        config = self.base / "inventory.yaml"
        inventory = yaml.safe_load((ROOT / "config/environments.example.yaml").read_text())
        inventory["environments"]["aws-dev"]["terraform"]["backend"] = {"type": "s3", "config_file": "dev.tfbackend"}
        config.write_text(yaml.safe_dump(inventory))
        variables = self.base / "bootstrap.tfvars"
        variables.touch()
        self.args = ["state-bootstrap", "--env", "aws-dev", "--config", str(config), "--bootstrap-vars", str(variables)]
        self.local = self.base / "bootstrap.tfstate"
        self.remote = self.base / "bootstrap.s3.tfbackend"
        self.outputs = {k: {"value": v} for k, v in {
            "foundation_account_id": "123456789012", "state_bucket_name": "fixture",
            "state_bucket_arn": "arn:aws:s3:::fixture", "root_state_access_policy_arns": {},
            "state_kms_key_arn": "external", "backend_configuration": {"dev": {"key": "dev"}}
        }.items()}
        self.listing = {"IsTruncated": False}
        self.plan = {"variables": {k: {"value": v} for k, v in {
            "state_bucket_name": "fixture", "aws_region": "us-east-1", "state_encryption": "existing-kms"
        }.items()}, "resource_changes": [{"type": "aws_s3_bucket", "address": "aws_s3_bucket.state",
                                          "mode": "managed", "change": {"actions": ["delete"],
                                          "before": {"id": "fixture", "arn": "arn:aws:s3:::fixture"}}}]}

    def read(self, cmd, **kwargs):
        if "output" in cmd:
            return json.dumps(self.outputs)
        if "show" in cmd:
            return json.dumps(self.plan)
        if "list-object-versions" in cmd or "list-multipart-uploads" in cmd:
            return json.dumps(self.listing)
        self.fail(cmd)

    def execute(self, options, expected, apply=False):
        with patch("subprocess.run") as run, patch("subprocess.check_output", side_effect=self.read):
            self.assertEqual(cli.main(self.args + options), expected)
            self.assertEqual(any("apply" in call.args[0] for call in run.call_args_list), apply)
            return [call.args[0] for call in run.call_args_list]

    def test_remote_reconnect_requires_foundation_outputs(self):
        self.remote.touch()
        calls = self.execute(["--export-only"], 0)
        self.assertIn("-backend-config=" + str(self.remote), calls[0])
        self.outputs.clear()
        self.execute([], 1)
        self.execute(["--retire"], 1)

    def test_retire_preview_and_confirm(self):
        self.local.touch()
        self.execute(["--retire"], 0)
        self.execute(["--retire", "--confirm", "wrong"], 1)
        self.execute(["--retire", "--confirm", "fixture"], 0, apply=True)

    def test_version_and_marker_block_retirement(self):
        self.local.touch()
        for field in ("Versions", "DeleteMarkers"):
            self.listing = {field: [{"Key": "dev/state"}], "IsTruncated": False}
            self.execute(["--retire", "--confirm", "fixture"], 1)

    def test_reused_key_cannot_enter_destroy_plan(self):
        self.local.touch()
        self.plan["resource_changes"].append({"type": "aws_kms_key", "address": "aws_kms_key.state[0]",
                                             "mode": "managed", "change": {"actions": ["delete"],
                                             "before": {"arn": "external"}}})
        self.execute(["--retire", "--confirm", "fixture"], 1)
