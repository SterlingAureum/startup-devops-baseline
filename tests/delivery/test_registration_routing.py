"""Exercise routing against real Git base and head trees."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts/delivery"))
import common
import flow


class RegistrationRoutingTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.git("init", "-q")
        self.catalog = self.root / "delivery/standard/config.json"
        self.catalog.parent.mkdir(parents=True)
        self.settings = json.loads(common.DEFAULT_CONFIG.read_text())
        self.settings["additional_apps"] = {}
        self.entry = {"source_check": ["docker", "build", "."], "deployments": {"aws-dev": "deploy"},
                      "publish": {"environment": "aws-dev"}}
        for name in ("weather", "stock"):
            folder = self.root / "apps" / name / "deploy"
            folder.mkdir(parents=True)
            (folder / "workload.yaml").touch()
            (folder.parent / "delivery.json").write_text(json.dumps(self.entry))
        self.descriptor = self.root / "apps/weather/delivery.json"
        self.base = self.commit()

    def git(self, *args):
        return subprocess.check_output(["git", *args], cwd=self.root, text=True).strip()

    def commit(self):
        self.catalog.write_text(json.dumps(self.settings))
        self.git("add", "-A")
        self.git("-c", "user.name=Fixture", "-c", "user.email=test@example.invalid",
                 "commit", "-q", "--allow-empty", "-m", "fixture")
        return self.git("rev-parse", "HEAD")

    def route(self):
        head = self.commit()
        with patch.object(common, "ROOT", self.root), patch.object(flow, "ROOT", self.root):
            cfg = common.config(self.catalog)
            return flow.classify(flow.changed_paths(self.base, head), cfg, base=self.base)

    def assert_manifest_only(self, route):
        self.assertTrue(route["bindings"])
        self.assertEqual(route["additional_tasks"], [{"app": "weather", "environment": "aws-dev"}])
        self.assertEqual(route["publish_apps"], [])
        self.assertFalse(any(route[key] for key in ("tests", "application", "iac", "render", "platform")))

    def test_move_source_out_and_restore_publication(self):
        dockerfile = self.descriptor.parent / "Dockerfile"
        dockerfile.touch()
        self.base = self.commit()
        dockerfile.unlink()
        self.descriptor.write_text(json.dumps({"deployments": self.entry["deployments"]}))
        self.assert_manifest_only(self.route())
        self.base = self.git("rev-parse", "HEAD")
        self.descriptor.write_text(json.dumps(self.entry))
        dockerfile.touch()
        route = self.route()
        self.assertEqual(route["publish_apps"], ["weather"])
        self.assertIn({"app": "weather", "scan_image": True}, route["additional_tasks"])

    def test_deployment_only_registration_and_mixed_source_publish(self):
        self.descriptor.unlink()
        self.base = self.commit()
        self.descriptor.write_text(json.dumps({"deployments": self.entry["deployments"]}))
        self.assert_manifest_only(self.route())
        self.base = self.git("rev-parse", "HEAD")
        (self.descriptor.parent / "deploy/workload.yaml").write_text("changed")
        (self.root / "apps/stock/server.py").touch()
        route = self.route()
        self.assertEqual(route["publish_apps"], ["stock"])
        self.assertCountEqual(route["additional_tasks"], [
            {"app": "weather", "environment": "aws-dev"}, {"app": "stock", "scan_image": True}])

    def test_policy_namespace_and_formatting_do_not_publish(self):
        for update in ({}, {"namespace": "other"}, {"required_profiles": ["clusters/local/platform"]},
                       {"publish": {"environment": "aws-dev", "merge_policy": "auto"}}):
            with self.subTest(update=update):
                self.descriptor.write_text(json.dumps(dict(self.entry, **update), indent=2))
                self.assert_manifest_only(self.route())

    def test_manifest_and_folder_renames_do_not_publish(self):
        deploy = self.descriptor.parent / "deploy"
        (deploy / "workload.yaml").rename(deploy / "app.yaml")
        self.entry["publish"]["manifest"] = "app.yaml"
        self.descriptor.write_text(json.dumps(self.entry))
        self.assert_manifest_only(self.route())
        deploy.rename(deploy.parent / "manifests")
        self.entry["deployments"]["aws-dev"] = "manifests"
        self.descriptor.write_text(json.dumps(self.entry))
        self.assert_manifest_only(self.route())

    def test_hook_change_runs_the_check_only_until_source_changes(self):
        self.entry["source_check"] = ["bash", "ci/check.sh"]
        self.descriptor.write_text(json.dumps(self.entry))
        route = self.route()
        self.assertEqual(route["additional_tasks"][-1], {"app": "weather"})
        self.assertEqual(route["publish_apps"], [])
        (self.descriptor.parent / "Dockerfile").touch()
        route = self.route()
        self.assertEqual(route["additional_tasks"][-1], {"app": "weather", "scan_image": True})
        self.assertEqual(route["publish_apps"], ["weather"])

    def test_first_registration_and_enabling_publish(self):
        self.descriptor.unlink()
        self.base = self.commit()
        self.descriptor.write_text(json.dumps(self.entry))
        self.assertEqual(self.route()["publish_apps"], ["weather"])
        self.base = self.git("rev-parse", "HEAD")
        checks = dict(self.entry)
        del checks["publish"]
        self.descriptor.write_text(json.dumps(checks))
        self.assert_manifest_only(self.route())
        self.base = self.git("rev-parse", "HEAD")
        self.descriptor.write_text(json.dumps(self.entry))
        route = self.route()
        self.assertEqual(route["publish_apps"], ["weather"])
        self.assertTrue(route["additional_tasks"][-1]["scan_image"])

    def test_mixed_policy_and_other_source_selects_only_the_source(self):
        self.entry["publish"]["merge_policy"] = "auto"
        self.descriptor.write_text(json.dumps(self.entry))
        (self.root / "apps/stock/server.py").touch()
        route = self.route()
        self.assertEqual(route["publish_apps"], ["stock"])
        self.assertEqual([t for t in route["additional_tasks"] if t.get("scan_image")],
                         [{"app": "stock", "scan_image": True}])
        (self.root / "apps/weather/server.py").touch()
        self.assertEqual(self.route()["publish_apps"], ["stock", "weather"])

    def test_catalog_migration_in_both_directions_and_shared_edits(self):
        self.descriptor.unlink()
        self.settings["additional_apps"]["weather"] = self.entry
        self.assert_manifest_only(self.route())
        self.base = self.git("rev-parse", "HEAD")
        self.entry["publish"]["merge_policy"] = "auto"
        self.assert_manifest_only(self.route())
        del self.settings["additional_apps"]["weather"]
        self.descriptor.write_text(json.dumps(self.entry))
        self.assert_manifest_only(self.route())
        self.settings["runtime"]["prometheus_port"] = 9999
        route = self.route()
        self.assertTrue(route["iac"] and route["tests"] and route["platform"])
        self.assertEqual(route["publish_apps"], [])

    def test_standard_policy_only_and_descriptor_removal(self):
        self.settings["application"]["merge_policy"] = "auto"
        route = self.route()
        self.assertFalse(route["tests"] or route["additional_tasks"] or route["publish_apps"])
        self.descriptor.unlink()
        route = self.route()
        self.assertTrue(route["bindings"])
        self.assertFalse(route["tests"] or route["additional_tasks"] or route["publish_apps"])
