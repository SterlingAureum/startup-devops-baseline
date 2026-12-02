from contextlib import redirect_stderr, redirect_stdout
import io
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
from aws_state import backend_summary


class StateBootstrapTests(unittest.TestCase):
    def test_init_creates_private_template_and_preserves_edits(self):
        with tempfile.TemporaryDirectory() as folder, patch("aws_state_bootstrap.subprocess.run") as run, patch(
            "aws_state_bootstrap.subprocess.check_output"
        ) as output, patch("pathlib.Path.home", return_value=Path(folder)):
            base = Path(folder)
            args = ["state-bootstrap", "--config", str(ROOT / "config/environments.example.yaml"), "--env", "aws-dev", "--init-config"]
            variables = base / ".local/state/startup-devops-baseline/state-bootstrap/123456789012/us-east-1/bootstrap.tfvars"
            self.assertEqual(cli.main(args + ["--dry-run"]), 0)
            self.assertFalse(variables.parent.exists())
            self.assertEqual(cli.main(args), 0)
            self.assertEqual(variables.read_bytes(), (ROOT / "infra/terraform/aws/state-bootstrap/terraform.tfvars.example").read_bytes())
            self.assertEqual(variables.stat().st_mode & 0o777, 0o600)
            variables.write_text("private edits")
            args[4] = "aws-test"
            self.assertEqual(cli.main(args), 0)
            self.assertEqual(variables.read_text(), "private edits")
            custom = base / "other/bootstrap.tfvars"
            self.assertEqual(cli.main(args + ["--bootstrap-vars", str(custom)]), 0)
            self.assertTrue(custom.is_file())
            run.assert_not_called()
            output.assert_not_called()

    def test_external_backend_is_private_offline_and_preserves_existing_files(self):
        with tempfile.TemporaryDirectory() as folder, patch("subprocess.run") as run, patch(
            "subprocess.check_output"
        ) as read:
            base = Path(folder)
            config = base / "inventory.yaml"
            inventory = yaml.safe_load((ROOT / "config/environments.example.yaml").read_text())
            env = inventory["environments"].pop("aws-test")
            inventory["environments"]["sandbox"] = env
            args = ["state-bootstrap", "--config", str(config), "--env", "sandbox", "--use-existing"]
            config.write_text(yaml.safe_dump(inventory))
            self.assertEqual(cli.main(args), 1)  # Local backend selected.
            env["terraform"]["backend"] = {"type": "s3", "config_file": "team/external.tfbackend"}
            config.write_text(yaml.safe_dump(inventory))
            path = base / "team/external.tfbackend"
            for extra in (["--bucket", "fixture"], ["--kms-key-id", "key"], ["--confirm", "fixture"]):
                self.assertEqual(cli.main(args + extra), 1)
            self.assertEqual(cli.main(args + ["--dry-run"]), 0)
            self.assertFalse(path.parent.exists())
            self.assertEqual(cli.main(args), 0)
            self.assertEqual(path.read_bytes(), (ROOT / "infra/terraform/aws/backend-config/test.s3.tfbackend.example").read_bytes())
            path.unlink()
            options = ["--bucket", "fixture", "--state-key", "custom/test.tfstate"]
            self.assertEqual(cli.main(args + options), 0)
            initial = path.read_bytes()
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            self.assertNotIn(b"kms_key_id", initial)
            self.assertIn(b'key = "custom/test.tfstate"', initial)
            self.assertEqual(cli.main(args + options), 0)
            kms = options + ["--kms-key-id", "fixture-arn", "--bucket-region", "us-east-2"]
            self.assertEqual(cli.main(args + kms), 1)
            self.assertEqual(path.read_bytes(), initial)
            path.unlink()
            self.assertEqual(cli.main(args + kms), 0)
            self.assertIn('region = "us-east-2"', path.read_text())
            self.assertIn('kms_key_id = "fixture-arn"', path.read_text())
            self.assertEqual(cli.main(args), 0)
            self.assertIn('kms_key_id = "fixture-arn"', path.read_text())
            run.assert_not_called()
            read.assert_not_called()

    def test_external_hint_and_new_foundation_arguments(self):
        with tempfile.TemporaryDirectory() as folder, patch("pathlib.Path.home", return_value=Path(folder)):
            base = Path(folder)
            inventory = yaml.safe_load((ROOT / "config/environments.example.yaml").read_text())
            inventory["environments"]["aws-test"]["terraform"]["backend"] = {"type": "s3", "config_file": "test.tfbackend"}
            config = base / "inventory.yaml"
            config.write_text(yaml.safe_dump(inventory))
            args = ["state-bootstrap", "--config", str(config)]
            for selection, stage in (([], "dev"), (["--env", "aws-test"], "test")):
                with redirect_stderr(io.StringIO()) as errors:
                    self.assertEqual(cli.main(args + selection + ["--use-existing", "--bucket", "fixture"]), 1)
                self.assertIn("--bucket fixture --state-key environments/" + stage + "/terraform.tfstate", errors.getvalue())
                self.assertIn("Editable template:", errors.getvalue())
            command = args + ["--env", "aws-test", "--create-new", "--bucket", "fixture",
                              "--encryption", "managed-kms", "--state-key", "team/test.tfstate"]
            plan = {"variables": {"state_bucket_name": {"value": "fixture"}}}
            with patch("subprocess.run") as run, patch("subprocess.check_output", return_value=json.dumps(plan)):
                with redirect_stdout(io.StringIO()) as output:
                    self.assertEqual(cli.main(command), 0)
                self.assertIn("--create-new --bucket fixture", output.getvalue())
                self.assertIn("--confirm fixture", output.getvalue())
                self.assertFalse(any("apply" in c.args[0] for c in run.call_args_list))
                variables = next(base.rglob("bootstrap.tfvars"))
                from aws_preflight import read_inputs
                values = read_inputs(variables)
                self.assertEqual(values["state_encryption"], "managed-kms")
                self.assertEqual(values["state_key_overrides"], {"test": "team/test.tfstate"})
                original = variables.read_bytes()
                self.assertEqual(cli.main(command + ["--project-name", "other"]), 1)
                self.assertEqual(variables.read_bytes(), original)

            for extra, mode in (([], "sse-s3"), (["--encryption", "existing-kms", "--kms-key-id",
                                                   "fixture-key-arn"], "existing-kms")):
                variables.unlink()
                args_create = args + ["--env", "aws-test", "--create-new", "--bucket", "fixture"] + extra
                outputs = {"foundation_account_id": {"value": "123456789012"},
                           "backend_configuration": {"value": {"test": {"bucket": "fixture", "key": "test/state"}}}}
                with patch("subprocess.run") as run, patch("subprocess.check_output", side_effect=[
                    json.dumps(plan), json.dumps(outputs)
                ]):
                    self.assertEqual(cli.main(args_create + ["--confirm", "fixture"]), 0)
                    self.assertEqual([c.args[0][2] for c in run.call_args_list], ["init", "plan", "apply"])
                self.assertEqual(read_inputs(variables)["state_encryption"], mode)
                (base / "test.tfbackend").unlink()

    def test_cli_exports_each_stage_from_one_foundation(self):
        with tempfile.TemporaryDirectory() as folder:
            base = Path(folder)
            variables = base / "bootstrap.tfvars"
            variables.touch()
            (base / "bootstrap.tfstate").touch()
            config = base / "environments.yaml"
            inventory = yaml.safe_load((ROOT / "config/environments.example.yaml").read_text())
            outputs = {"foundation_account_id": {"value": "123456789012"}, "backend_configuration": {"value": {}}}
            for stage in ("dev", "test"):
                backend = {"type": "s3", "config_file": stage + ".tfbackend"}
                inventory["environments"]["aws-" + stage]["terraform"]["backend"] = backend
                outputs["backend_configuration"]["value"][stage] = {"bucket": "fixture", "key": stage, "encrypt": True}
            config.write_text(yaml.safe_dump(inventory))
            for mode in ("sse-s3", "existing-kms", "managed-kms"):
                for stage in ("dev", "test"):
                    with self.subTest(mode=mode, stage=stage):
                        values = outputs["backend_configuration"]["value"][stage]
                        if mode != "sse-s3":
                            values["kms_key_id"] = mode + "-fixture"
                        args = ["state-bootstrap", "--config", str(config), "--env", "aws-" + stage,
                                "--bootstrap-vars", str(variables)]
                        if stage == "test":
                            args.append("--export-only")
                        with patch("aws_state_bootstrap.subprocess.run") as run, patch(
                            "aws_state_bootstrap.subprocess.check_output", side_effect=lambda cmd, **kw: json.dumps({"variables": {"state_bucket_name": {"value": "fixture"}}} if "show" in cmd else outputs)
                        ):
                            if stage == "dev":
                                self.assertEqual(cli.main(args), 0)
                                self.assertFalse((base / (stage + ".tfbackend")).exists())
                                self.assertEqual(cli.main(args + ["--confirm", "wrong"]), 1)
                                self.assertNotIn("apply", [call.args[0][2] for call in run.call_args_list])
                                run.reset_mock()
                            self.assertEqual(cli.main(args + (["--confirm", "fixture"] if stage == "dev" else [])), 0)
                            commands = [call.args[0][2] for call in run.call_args_list]
                            self.assertEqual(commands, ["init", "plan", "apply"] if stage == "dev" else ["init"])
                            path = base / (stage + ".tfbackend")
                            content = path.read_text()
                            self.assertIn(f'key = "{stage}"', content)
                            self.assertIn('allowed_account_ids = ["123456789012"]', content)
                            self.assertEqual("kms_key_id" in content, mode != "sse-s3")
                            self.assertEqual(cli.main(args + ["--export-only"]), 0)
                            path.write_text("private overrides")
                            self.assertEqual(cli.main(args + ["--export-only"]), 1)
                            self.assertEqual(path.read_text(), "private overrides")
                            path.unlink()

    def test_existing_destination_stops_before_apply(self):
        with tempfile.TemporaryDirectory() as folder:
            base = Path(folder)
            config = base / "inventory.yaml"
            inventory = yaml.safe_load((ROOT / "config/environments.example.yaml").read_text())
            inventory["environments"]["aws-dev"]["terraform"]["backend"] = {"type": "s3", "config_file": "dev.tfbackend"}
            config.write_text(yaml.safe_dump(inventory))
            (base / "bootstrap.tfvars").touch()
            target = base / "dev.tfbackend"
            target.write_text("existing configuration")
            args = ["state-bootstrap", "--config", str(config), "--env", "aws-dev", "--bootstrap-vars", str(base / "bootstrap.tfvars")]
            with patch("aws_state_bootstrap.subprocess.run") as run, patch("aws_state_bootstrap.subprocess.check_output") as read:
                self.assertEqual(cli.main(args), 1)
                run.assert_not_called()
                read.assert_not_called()
                (base / "bootstrap.tfstate").touch()
                change = {"after": {"dev": {"bucket": "new-bucket"}}, "after_unknown": False}
                read.side_effect = ["{}", json.dumps({"variables": {"state_bucket_name": {"value": "fixture"}}, "output_changes": {"backend_configuration": change}})]
                self.assertEqual(cli.main(args), 1)
                self.assertEqual([c.args[0][2] for c in run.call_args_list], ["init", "plan"])
                self.assertEqual(target.read_text(), "existing configuration")

    def test_summary_only_prints_backend_identifiers(self):
        with tempfile.TemporaryDirectory() as folder:
            base = Path(folder)
            config = dict(bucket="bucket", key="custom/path", kms_key_id="kms-key", secret_key="do-not-print")
            (base / "terraform.tfstate").write_text(json.dumps({"backend": {"config": config}}))
            result = backend_summary({"type": "s3", "config_file": "backend"}, base, base)
            self.assertIn("s3://bucket/custom/path", result)
            self.assertIn("kms-key", result)
            self.assertNotIn("do-not-print", result)
            result = backend_summary({"type": "local", "path": "dev.tfstate"}, base, base)
            self.assertIn(str(base / "dev.tfstate"), result)
