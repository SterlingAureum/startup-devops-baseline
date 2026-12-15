"""Application selection, connection isolation and report aggregation."""
from contextlib import nullcontext, redirect_stderr, redirect_stdout
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

import yaml

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts/ops"))
import cli
import app_verify
import aws_deploy
from configuration import EXAMPLE_CONFIG, OpsError
from common import Rejected
import runtime_verify
import verification


class AppVerificationTests(unittest.TestCase):
    def setUp(self):
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        self.home = Path(home.name)
        self.inventory = self.home / "environments.yaml"
        data = yaml.safe_load(EXAMPLE_CONFIG.read_text())
        data["environments"]["laptop"] = data["environments"].pop("local")
        data["environments"]["laptop"]["kind"]["cluster"] = "lab"
        self.inventory.write_text(yaml.safe_dump(data))
        self.rev = "a" * 40
        self.row = {"app": "demo-api", "environment": "local", "profile": "clusters/local/platform",
                    "root_manifest": "clusters/local/root-app.yaml", "target_revision": "HEAD",
                    "argocd_application": "demo-api", "namespace": "startup-apps", "workload": {},
                    "source_commit": None, "image": {"reference": "image", "digest": "sha256:" + "b" * 64},
                    "http": {"metrics_path": "/metrics"}}
        self.plan = {"gitops_revision": self.rev, "targets": [self.row]}

    def call(self, *flags, env="laptop", command="verify", code=0):
        with redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()) as err:
            status = cli.main([command, "--config", str(self.inventory), "--env", env, *flags])
        self.assertEqual(status, code, (out.getvalue(), err.getvalue()))
        return json.loads(out.getvalue()) if out.getvalue() else None

    def test_preview_resolves_alias_without_render_or_connection(self):
        with patch.object(subprocess, "run") as run, patch.object(app_verify, "connection") as conn:
            report = self.call("--app", "demo-api", "--http", "--dry-run")
            self.assertEqual(report["context"], "kind-lab")
            self.assertEqual(report["environment"], "local")
            self.assertEqual(report["inventory_environment"], "laptop")
            self.assertFalse(report["executed"])
            self.assertTrue(report["http"])
            run.assert_not_called()
            conn.assert_not_called()

    def test_invalid_combinations_do_not_touch_cluster(self):
        with patch.object(subprocess, "run") as run, patch.object(app_verify, "connection") as conn:
            self.call("--http", code=1)
            self.call("--all-apps", command="deploy", code=1)
            self.call("--app", "demo-api", "--confirm", "lab", code=1)
            self.call("--all-apps", "--timeout", "0", code=1)
            self.call("--app", "missing-app", code=1)
            self.call("--all-apps", "--repo-url", "https://example.invalid/other.git", code=1)
            self.call("--app", "demo-api", "--cluster", "wrong", env="aws-dev", code=1)
            run.assert_not_called()
            conn.assert_not_called()

    def test_single_http_uses_rendered_plan_and_selected_kind_context(self):
        with patch.object(runtime_verify, "runtime_plan", return_value=self.plan) as plan, \
                patch.object(runtime_verify, "git", return_value=(ROOT / self.row["root_manifest"]).read_text()), \
                patch.object(app_verify.local, "Driver") as driver, patch.object(runtime_verify, "reader") as reader, \
                patch.object(runtime_verify, "verify", return_value={"target_revision": "main"}) as verify:
            driver.return_value.kubeconfig = "/isolated/config"
            report = self.call("--app", "demo-api", "--revision", "main", "--timeout", "23", "--http")
            self.assertEqual(plan.call_args.args[1:], ("demo-api", "local", self.row["profile"]))
            reader.assert_called_once_with(Path("/isolated/config"), "kind-lab")
            driver.return_value.deploy.assert_not_called()
            _, target, timeout = verify.call_args.args
            self.assertEqual(timeout, 23)
            self.assertEqual(target["expected_refs"], {"main"})
            self.assertEqual(target["http_checks"], {"expected": None, "metric": None})
            self.assertEqual(report["gitops_revision"], self.rev)
            self.assertEqual(report["result"], "passed")
            with self.assertRaises(Rejected):
                verification.require_pass(report, "demo-api", "local")

    def test_all_checks_share_a_plan_and_report_failure_without_skipping_next_app(self):
        cfg = app_verify.config()
        cfg["additional_apps"]["weather"] = {}
        self.plan["targets"].append(dict(self.row, app="weather", argocd_application="weather"))
        with patch.object(app_verify, "config", return_value=cfg), \
                patch.object(runtime_verify, "runtime_plan", return_value=self.plan) as plan, \
                patch.object(runtime_verify, "git", return_value=(ROOT / self.row["root_manifest"]).read_text()), \
                patch.object(app_verify, "connection", return_value=nullcontext(Mock())), \
                patch.object(runtime_verify, "verify", side_effect=[Rejected("bad image"), {"target_revision": "main"}]) as verify:
            report = self.call("--all-apps", code=1)
            plan.assert_called_once()
            self.assertIsNone(plan.call_args.args[1])
            self.assertEqual(report["result"], "failed")
            self.assertEqual([a["result"] for a in report["applications"]], ["failed", "passed"])
            self.assertEqual(report["applications"][0]["reason"], "bad image")
            self.assertNotIn("http_checks", verify.call_args.args[1])
            self.assertEqual(verify.call_args.args[2], 120)
            verify.side_effect = [{"target_revision": "main"}, {"target_revision": "HEAD"}]
            report = self.call("--all-apps", "--http", code=1)
            self.assertIn("tracking ref changed", report["reason"])
            for call in verify.call_args_list[-2:]:
                self.assertEqual(call.args[1]["http_checks"], {"expected": None, "metric": None})

    def test_dirty_empty_and_unsupported_http_fail_before_connection(self):
        with patch.object(app_verify, "connection") as conn, \
                patch.object(runtime_verify, "git", return_value=(ROOT / self.row["root_manifest"]).read_text()), \
                patch.object(runtime_verify, "runtime_plan") as plan:
            for change in ({"gitops_revision": None}, {"targets": []}, {"targets": [dict(self.row, http=None)]}):
                plan.return_value = {**self.plan, **change}
                self.assertEqual(self.call("--all-apps", "--http", code=1)["result"], "failed")
            conn.assert_not_called()

    def test_explicit_sha_checks_snapshot_without_forcing_pin(self):
        cfg = app_verify.config()
        with patch.object(runtime_verify, "runtime_plan", return_value=self.plan), \
                patch.object(runtime_verify, "git", return_value=(ROOT / self.row["root_manifest"]).read_text()):
            target, = app_verify.targets(cfg, self.row, "demo-api", self.rev, False)
            self.assertEqual(target["expected_refs"], {"HEAD", "main", self.rev})
            with self.assertRaisesRegex(OpsError, "SHA differs"):
                app_verify.targets(cfg, self.row, "demo-api", "b" * 40, False)

    def test_http_readiness_does_not_require_a_service_monitor(self):
        self.row["http"] = {"service": "demo-api-stable", "path": "/ready", "metrics_path": None}
        with patch.object(runtime_verify, "runtime_plan", return_value=self.plan), \
                patch.object(runtime_verify, "git", return_value=(ROOT / self.row["root_manifest"]).read_text()):
            target, = app_verify.targets(app_verify.config(), self.row, "demo-api", None, True)
        self.assertEqual(target["http"]["path"], "/ready")
        self.assertEqual(target["http_checks"], {"expected": None, "metric": None})

    def test_aws_dry_run_uses_tfvars_profile_without_cloud_or_terraform_calls(self):
        with patch.object(subprocess, "run") as run:
            for stage, mode, profile in (("dev", "alb-http", "dev-alb-http"), ("dev", "https", "dev-no-database"),
                                         ("test", "https", "test-no-database")):
                name = "aws-" + stage
                (self.home / (name + ".tfvars")).write_text(
                    f'project_name = "sample"\nenvironment = "{stage}"\naws_region = "us-east-1"\ndemo_endpoint_mode = "{mode}"\n')
                report = self.call("--all-apps", "--http", "--dry-run", env=name)
                self.assertEqual(report["context"], "sample-" + stage)
                self.assertEqual(report["profile"], "clusters/aws/profiles/" + profile)
            run.assert_not_called()

    def test_eks_uses_ephemeral_config_and_rejects_wrong_account_or_endpoint(self):
        env = {"driver": "aws", "aws": {"region": "us-east-1", "expected_account_id": "123456789012"}}
        name = "sample-dev"
        arn = "arn:aws:eks:us-east-1:123456789012:cluster/" + name
        cluster = Mock(env={"AWS_PROFILE": "dev"})
        live = {"status": "ACTIVE", "arn": arn, "endpoint": "https://eks.example.invalid"}
        kube = {"current-context": name, "clusters": [{"name": arn, "cluster": {"server": live["endpoint"]}}],
                "contexts": [{"name": name, "context": {"cluster": arn}}]}
        with patch.object(aws_deploy, "operator_cluster", return_value=cluster), \
                patch.object(aws_deploy, "run", return_value=json.dumps(kube)) as run, \
                patch.object(runtime_verify, "reader") as reader:
            cluster.aws.return_value = json.dumps({"cluster": live})
            with app_verify.connection(None, env, name):
                path, context = reader.call_args.args
                self.assertTrue(path.is_file())
                self.assertEqual(context, name)
                self.assertEqual(reader.call_args.kwargs["env"], cluster.env)
                self.assertIn("--dry-run", run.call_args.args[0])
            self.assertFalse(path.exists())
            for change in ({"arn": arn.replace("123456789012", "012345678901")}, {"endpoint": "https://other.invalid"}):
                cluster.aws.return_value = json.dumps({"cluster": {**live, **change}})
                with self.assertRaises(OpsError), app_verify.connection(None, env, name):
                    self.fail("unexpected cluster accepted")
            reader.assert_called_once()
