import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts/delivery"))
import app_release
import check_plan
import common
import flow


class DescriptorTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.catalog = self.root / "config.json"
        self.catalog.write_bytes(common.DEFAULT_CONFIG.read_bytes())
        cfg = json.loads(self.catalog.read_text())
        cfg["additional_apps"] = {}
        self.catalog.write_text(json.dumps(cfg))
        self.entry = {"source_check": ["docker", "build", "."], "deployments": {"aws-dev": "deploy"},
                      "publish": {"environment": "aws-dev"}}
        for name in ("echo", "other"):
            root = self.root / "apps" / name
            (root / "deploy").mkdir(parents=True)
            (root / "deploy/workload.yaml").touch()
            (root / "delivery.json").write_text(json.dumps(self.entry))
        self.addCleanup(patch.stopall)
        patch.object(common, "ROOT", self.root).start()

    def test_discovery_and_mixed_routing(self):
        cfg = common.config(self.catalog)
        self.assertEqual(sorted(cfg["additional_apps"]), ["echo", "other"])
        route = flow.classify(["apps/echo/delivery.json", "apps/other/deploy/workload.yaml",
                               "infra/terraform/main.tf"], cfg)
        self.assertTrue(route["iac"])
        self.assertEqual(route["publish_apps"], ["echo"])
        self.assertEqual(route["additional_tasks"], [{"app": "echo", "environment": "aws-dev"}, {"app": "echo", "scan_image": True},
                                                     {"app": "other", "environment": "aws-dev"}])
        for paths in (["apps/echo/deploy/workload.yaml"], ["scripts/delivery/flow.py"], []):
            self.assertEqual(flow.classify(paths, cfg)["publish_apps"], [])
        self.assertEqual(flow.classify([], cfg, True, "other")["publish_apps"], ["other"])

    def test_migration_and_invalid_targets(self):
        cfg = json.loads(self.catalog.read_text())
        cfg["additional_apps"]["echo"] = self.entry
        self.catalog.write_text(json.dumps(cfg))
        with self.assertRaisesRegex(common.Rejected, "registered in both"):
            common.config(self.catalog)
        (self.root / "apps/echo/delivery.json").unlink()
        cfg = common.config(self.catalog)
        for policy in ({"environment": "aws-prod"}, {"environment": "aws-dev", "merge_policy": "always"},
                       {"environment": "aws-dev", "manifest": "../delivery.json"}):
            cfg["additional_apps"]["echo"]["publish"] = policy
            with self.assertRaises(common.Rejected):
                flow.classify([], cfg)

    def test_checked_plan_only_releases_from_main(self):
        cfg = common.config(self.catalog)
        outputs = {k: json.dumps(v) for k, v in flow.classify(["apps/echo/src/x"], cfg).items()}
        outputs.update(application_id="demo-api", base="a" * 40)
        env = dict(REQUEST_PUBLISH="false", GITHUB_EVENT_NAME="push", GITHUB_REF="refs/heads/main", GITHUB_SHA="b" * 40,
                   GITHUB_RUN_ID="1", GITHUB_RUN_ATTEMPT="1", GITHUB_REPOSITORY="team/fork")
        self.assertEqual(check_plan.record(outputs, env)["publish_apps"], ["echo"])
        self.assertFalse(check_plan.record(outputs, env)["publish_image"])
        for event, ref in (("pull_request", "refs/pull/2/merge"), ("workflow_dispatch", "refs/heads/topic")):
            self.assertEqual(check_plan.record(outputs, dict(env, GITHUB_EVENT_NAME=event,
                                                            GITHUB_REF=ref))["publish_apps"], [])


class ManifestTests(unittest.TestCase):
    def test_only_selected_image_changes(self):
        old = "seed/rehearsal@sha256:" + "a" * 64
        new = "ghcr.io/team/fork/echo@sha256:" + "b" * 64
        manifest = f"""kind: Deployment
metadata: {{name: echo}}
spec:
  template:
    spec:
      containers:
        - name: echo
          image: '{old}' # retain this comment
        - name: metrics
          image: {old}
---
kind: Service
metadata: {{name: echo}}
"""
        self.assertEqual(app_release.replace_image(manifest, "echo", new), manifest.replace(old, new, 1))
        with self.assertRaisesRegex(common.Rejected, "Expected one Deployment"):
            app_release.replace_image(manifest, "another", new)


class MergePolicyTests(unittest.TestCase):
    url = "https://github.com/example/fork/pull/42"
    head = "b" * 40

    def run_policy(self, mode, responses):
        with patch.dict(os.environ, GITHUB_REPOSITORY="example/fork"), \
                patch.object(app_release, "summary") as summary, \
                patch.object(app_release, "gh", side_effect=responses) as github:
            app_release.merge_policy(self.url, self.head, mode)
            return github.call_args_list, summary.call_args_list

    def test_manual_never_requests_a_merge(self):
        calls, _ = self.run_policy("manual", [])
        self.assertEqual(calls, [])

    def test_auto_requires_gate_and_expected_head(self):
        settings = '{"allow_auto_merge":true,"allow_squash_merge":true}'
        classic = '{"protection":{"required_status_checks":{"strict":true,"contexts":["delivery quality-gates"]}}}'
        rule = [[{"type": "required_status_checks",
                  "parameters": {"strict_required_status_checks_policy": True, "required_status_checks": [{"context": "delivery quality-gates"}]}}]]
        for responses in ([settings, classic, ""], [settings, "{}", json.dumps(rule), ""]):
            calls, _ = self.run_policy("auto", responses)
            self.assertEqual(calls[-1].args, ("pr", "merge", self.url, "--auto",
                                              "--match-head-commit", self.head, "--squash"))

    def test_loose_gate_requires_manual_review(self):
        settings = '{"allow_auto_merge":true,"allow_squash_merge":true}'
        rule = {"strict_required_status_checks_policy": False,
                "required_status_checks": [{"context": "delivery quality-gates"}]}
        rules = [[{"type": "required_status_checks", "parameters": rule}]]
        calls, summary = self.run_policy("auto", [settings, "{}", json.dumps(rules)])
        self.assertFalse(any(call.args[:2] == ("pr", "merge") for call in calls))
        self.assertIn("up-to-date", summary[-1].args[0])

    def test_unavailable_auto_leaves_pr_for_review(self):
        for responses in (['{}'], ['{"allow_auto_merge":true}', '{}', '[[]]'],
                          [subprocess.CalledProcessError(1, "gh", stderr="insufficient permission")]):
            calls, summary = self.run_policy("auto", responses)
            self.assertFalse(any(call.args[:2] == ("pr", "merge") for call in calls))
            self.assertIn(self.url, summary[0].args[0])
            self.assertIn("manual", summary[-1].args[0].lower())
