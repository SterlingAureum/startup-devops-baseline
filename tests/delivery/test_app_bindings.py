from contextlib import redirect_stdout
from copy import deepcopy
import io
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
import unittest
from unittest.mock import patch

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts/delivery"))
import app_bindings
import binding_report
import common
import flow
import gitops


class AppBindingsTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tree = Path(tmp.name).resolve()
        self.folder = self.tree / "apps/weather/deploy"
        self.folder.mkdir(parents=True)
        self.entry = {"source_check": ["docker", "build", "."], "deployments": {"aws-dev": "deploy"}}
        self.cfg = common.config()
        self.cfg["additional_apps"] = {"weather": self.entry}
        self.profile = "clusters/aws/profiles/dev-alb-http"
        self.root = common.load_yaml(common.repo_path(self.profile + "/root-app.yaml"))
        self.child = {
            "kind": "Application", "apiVersion": "argoproj.io/v1alpha1",
            "metadata": {"name": "weather-aws-dev", "namespace": "argocd"},
            "spec": {"source": dict(self.root["spec"]["source"], path="apps/weather/deploy"),
                     "destination": {"server": "https://kubernetes.default.svc", "namespace": "startup-apps"}},
        }

    def resolve(self, *children):
        return app_bindings.resolve_bindings(self.cfg, "aws-dev", self.root, children, self.tree)

    def test_stage_then_attach_and_protect_profile(self):
        self.assertEqual(self.resolve(), {})
        self.entry["required_profiles"] = [self.profile]
        with self.assertRaisesRegex(common.Rejected, "missing required.*weather"):
            self.resolve()
        self.assertEqual(self.resolve(self.child)["weather"]["path"], "apps/weather/deploy")
        with self.assertRaisesRegex(common.Rejected, "duplicate binding"):
            self.resolve(self.child, self.child)

    def test_incorrect_sources_and_destinations_fail(self):
        for field, value in (("path", "apps/weather/missing"), ("path", "apps/unrelated/deploy"),
                             ("targetRevision", "stale"), ("repoURL", "https://example.invalid/project")):
            child = deepcopy(self.child)
            child["spec"]["source"][field] = value
            with self.subTest(field=field), self.assertRaisesRegex(common.Rejected, "weather.*" + field):
                self.resolve(child)
        self.child["spec"]["destination"]["namespace"] = "other"
        with self.assertRaisesRegex(common.Rejected, "namespace"):
            self.resolve(self.child)
        self.entry["namespace"] = "other"
        self.child["metadata"]["name"] = "custom-name"
        self.assertIn("weather", self.resolve(self.child))
        self.child["spec"]["source"]["kustomize"] = {"images": ["other"]}
        with self.assertRaisesRegex(common.Rejected, "overrides"):
            self.resolve(self.child)

    def test_local_commit_and_shared_path(self):
        local = common.load_yaml(common.repo_path("clusters/local/root-app.yaml"))
        local["spec"]["source"]["targetRevision"] = "b" * 40
        self.child["metadata"]["name"] = "weather"
        self.child["spec"]["source"]["targetRevision"] = "b" * 40
        result = app_bindings.resolve_bindings(self.cfg, "local", local, [self.child], self.tree)
        self.assertEqual(result["weather"]["targets"], ["aws-dev"])
        self.entry["deployments"]["local"] = "local"
        with self.assertRaisesRegex(common.Rejected, "expected path"):
            app_bindings.resolve_bindings(self.cfg, "local", local, [self.child], self.tree)

    def test_routing_checks_bindings_without_publishing(self):
        with patch.object(common, "ROOT", self.tree):
            for path in ("apps/weather/deploy/workload.yaml", self.profile + "/weather.yaml"):
                route = flow.classify([path], self.cfg)
                self.assertTrue(route["bindings"])
                self.assertFalse(route["publish_apps"] or route["application"] or route["tests"])
            self.assertFalse(flow.classify(["apps/weather/src/run.py"], self.cfg)["bindings"])
            self.assertTrue(flow.classify(["apps/weather/delivery.json"], self.cfg)["bindings"])

    @unittest.skipUnless(shutil.which("kubectl"), "requires kubectl")
    def test_real_kustomize_root_detects_drift_and_reports_detachment(self):
        cfg = self.cfg
        cfg["environments"] = {"aws-dev": {"root_manifest": self.profile + "/root-app.yaml",
                                          "application": "sample", "release": None,
                                          "cluster_paths": [self.profile + "/"]}}
        folder = self.tree / self.profile
        folder.mkdir(parents=True)
        (folder / "root-app.yaml").write_text(yaml.safe_dump(self.root))
        (folder / "kustomization.yaml").write_text("resources: [child.yaml]\n")
        (folder / "child.yaml").write_text(yaml.safe_dump(self.child))
        (self.folder / "kustomization.yaml").write_text("resources: [workload.yaml]\n")
        image = "example.invalid/weather@sha256:" + "d" * 64
        (self.folder / "workload.yaml").write_text(yaml.safe_dump({
            "apiVersion": "apps/v1", "kind": "Deployment", "metadata": {"name": "weather"},
            "spec": {"template": {"spec": {"containers": [{"name": "weather", "image": image}]}}}}))
        policy = Path(flow.additional_apps.LIMIT_RANGE)
        (self.tree / policy).parent.mkdir(parents=True)
        shutil.copy(common.repo_path(str(policy)), self.tree / policy)
        catalog = self.tree / "delivery/standard/config.json"
        catalog.parent.mkdir(parents=True)
        catalog.write_text(json.dumps(cfg))
        summary = self.tree / "summary.md"
        with patch.object(common, "ROOT", self.tree), patch.object(binding_report, "ROOT", self.tree), \
                patch.object(gitops, "ROOT", self.tree), patch.dict(os.environ, {"GITHUB_STEP_SUMMARY": str(summary)}), \
                redirect_stdout(io.StringIO()):
            report = binding_report.report_bindings(cfg)
            self.assertEqual(report["bindings"][0]["images"], [image])
            self.assertEqual(report["registrations"][0]["consumers"], [self.profile])
            self.assertIn("| App | Registered target |", summary.read_text())
            self.assertIn(f"<code>{self.profile}</code>", summary.read_text())
            with tempfile.TemporaryDirectory() as base:
                shutil.copytree(self.tree, base, dirs_exist_ok=True)
                self.folder.rename(self.tree / "apps/weather/kustomize")
                self.entry["deployments"]["aws-dev"] = "kustomize"
                self.child["spec"]["source"]["path"] = "apps/weather/kustomize"
                (folder / "child.yaml").write_text(yaml.safe_dump(self.child))
                moved = binding_report.report_bindings(cfg, Path(base))
                self.assertEqual(moved["removed"], [])
                self.assertEqual(moved["path_changes"][0]["previous_path"], "apps/weather/deploy")
                self.assertEqual(moved["path_changes"][0]["path"], "apps/weather/kustomize")
                self.assertIn("Changed GitOps source paths", summary.read_text())
                self.assertNotIn("Review removed GitOps bindings", summary.read_text())
                self.child["spec"]["source"]["path"] = "apps/weather/missing"
                (folder / "child.yaml").write_text(yaml.safe_dump(self.child))
                with self.assertRaisesRegex(common.Rejected, "weather.*missing"):
                    gitops.render_environment(cfg, "aws-dev")
                (folder / "kustomization.yaml").write_text("resources: []\n")
                report = binding_report.report_bindings(cfg, Path(base))
                self.assertEqual(report["registrations"][0]["consumers"], [])
                self.assertEqual(report["removed"][0]["application"], "weather-aws-dev")
                self.assertIn("Review removed GitOps bindings", summary.read_text())
                self.assertIn("<code>weather-aws-dev</code>", summary.read_text())
