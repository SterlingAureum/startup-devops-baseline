"""Runtime inventory tests use only Git fixtures and offline renderers."""
from copy import deepcopy
from pathlib import Path
import shutil
import sys
import tempfile
import unittest
from unittest.mock import patch

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts/delivery"))
import additional_apps
import common
import runtime_plan as plan


class RuntimePlanTests(unittest.TestCase):
    digest = "sha256:" + "a" * 64
    ref = "registry.example:5000/team/weather@" + digest

    def setUp(self):
        self.cfg = common.config()
        self.cfg["additional_apps"] = {}
        self.workload = {"apiVersion": "apps/v1", "kind": "Deployment",
                         "metadata": {"name": "weather", "namespace": "startup-apps"},
                         "spec": {"template": {"spec": {"containers": [
                             {"name": "proxy", "image": "example/proxy@" + self.digest},
                             {"name": "weather", "image": self.ref}]}}}}
        self.binding = {"targets": ["aws-dev"], "namespace": "startup-apps"}

    def test_registry_port_and_local_tag(self):
        expected = plan.image_identity(self.ref, "aws-dev")
        self.assertEqual(expected["repository"], "registry.example:5000/team/weather")
        self.assertEqual(expected["digest"], self.digest)
        local = plan.image_identity("localhost:5000/app:dev", "local")
        self.assertEqual(local["tag"], "dev")
        self.assertIsNone(local["digest"])
        for ref in ("app:latest", "repo@bad", "repo@@" + self.digest, "@" + self.digest):
            with self.subTest(ref=ref), self.assertRaises(common.Rejected):
                plan.image_identity(ref, "aws-dev")

    def test_workload_must_have_one_target_container_and_correct_namespace(self):
        identity, ref = plan.workload_identity(self.workload, "startup-apps", "weather")
        self.assertEqual(identity["kind"], "Deployment")
        self.assertEqual(ref, self.ref)
        with self.assertRaisesRegex(common.Rejected, "namespace"):
            plan.workload_identity(self.workload, "other", "weather")
        containers = self.workload["spec"]["template"]["spec"]["containers"]
        containers.append(deepcopy(containers[-1]))
        with self.assertRaisesRegex(common.Rejected, "one container"):
            plan.workload_identity(self.workload, "startup-apps", "weather")

    def test_ambiguous_workloads_rejected_and_unpublished_folder_has_no_release(self):
        self.cfg["additional_apps"]["weather"] = {"publish": {"environment": "aws-dev"}}
        docs = [self.workload]
        with self.assertRaisesRegex(common.Rejected, "one Kustomize Deployment"):
            plan.kustomize_target(self.cfg, "weather", self.binding, docs * 2)
        self.binding["targets"] = ["local"]
        identity, ref, manifest, publish = plan.kustomize_target(self.cfg, "weather", self.binding, docs)
        self.assertEqual((identity["container"], ref, manifest, publish), ("weather", self.ref, None, None))

    def test_unknown_app_environment_and_profile_rejected(self):
        for selector in ({"app": "missing"}, {"environment": "unknown"},
                         {"environment": "local", "profile": "clusters/aws/profiles/dev-alb-http"}):
            with self.subTest(selector=selector), self.assertRaisesRegex(common.Rejected, "Unknown"):
                plan.runtime_plan(self.cfg, **selector)

    @unittest.skipUnless(shutil.which("helm") and shutil.which("kubectl"), "requires Helm and kubectl")
    def test_standard_profile_uses_rendered_chart_and_release(self):
        cfg = common.config()
        app = cfg["application"]
        profile = "clusters/aws/profiles/dev-alb-http"
        result = plan.runtime_plan(cfg, app["release_name"], "aws-dev", profile)
        self.assertEqual(result["mode"], "offline")
        row, = result["targets"]
        release = common.release(common.repo_path(row["release_file"]))
        self.assertEqual(row["argocd_application"], cfg["environments"]["aws-dev"]["application"])
        self.assertEqual(row["workload"]["container"], app["container"])
        self.assertEqual(row["workload"]["kind"], "Rollout")
        self.assertEqual(row["source_commit"], release["delivery"]["sourceCommit"])
        self.assertEqual(row["image"]["digest"], release["image"]["digest"])
        self.assertEqual(row["renderer"], "helm")
        self.assertEqual(row["http"]["service"], "demo-api-stable")
        self.assertEqual(row["http"]["path"], "/ready")
        self.assertEqual(row["http"]["metrics_path"], "/metrics")

    @unittest.skipUnless(shutil.which("kubectl"), "requires kubectl")
    def test_shared_custom_path_uses_consumer_and_catches_image_override(self):
        with tempfile.TemporaryDirectory() as tmp:
            tree = Path(tmp).resolve()
            folder = tree / "apps/weather/overlays/dev"
            folder.mkdir(parents=True)
            (folder / "app.yaml").write_text(yaml.safe_dump(self.workload))
            kustomization = folder / "kustomization.yaml"
            kustomization.write_text("resources: [app.yaml]\n")
            limits = tree / additional_apps.LIMIT_RANGE
            limits.parent.mkdir(parents=True)
            shutil.copy(common.repo_path(additional_apps.LIMIT_RANGE), limits)
            self.cfg["additional_apps"]["weather"] = {
                "source_check": ["unused"], "deployments": {"aws-dev": "overlays/dev"},
                "publish": {"environment": "aws-dev", "manifest": "app.yaml"}}
            self.cfg["environments"] = {env: {"root_manifest": env, "cluster_paths": []}
                                        for env in ("local", "aws-dev")}

            def parent(cfg, env, manifest, transition=None):
                source = {"repoURL": "https://example.invalid/team/app", "path": "clusters/" + env,
                          "targetRevision": "HEAD" if env == "local" else "main"}
                root = {"metadata": {"name": "root"}, "spec": {"source": source, "destination": {"namespace": "cd"}}}
                child = {"apiVersion": "argoproj.io/v1alpha1", "kind": "Application",
                         "metadata": {"name": "weather-" + env},
                         "spec": {"source": dict(source, path="apps/weather/overlays/dev"),
                                  "destination": {"namespace": "startup-apps", "server": "https://kubernetes.default.svc"}}}
                return root, [child]

            with patch.object(common, "ROOT", tree), patch.object(plan, "ROOT", tree), \
                    patch.object(plan, "render_parent", side_effect=parent):
                common.git("init", "-q")
                common.git("add", ".")
                common.git("-c", "user.name=Fixture", "-c", "user.email=test@example.invalid", "commit", "-qm", "seed")
                report = plan.runtime_plan(self.cfg, "weather")
                self.assertEqual(report["gitops_revision"], common.git("rev-parse", "HEAD"))
                local, dev = report["targets"]
                self.assertEqual((local["environment"], dev["environment"]), ("local", "aws-dev"))
                self.assertEqual(local["argocd_application"], "weather-local")
                self.assertEqual(local["publish_target"], "aws-dev")
                self.assertEqual(local["release_file"], "apps/weather/overlays/dev/app.yaml")
                self.assertEqual(local["image"], dev["image"])
                self.assertEqual(local["image"]["reference"], self.ref)
                self.assertIsNone(local["source_commit"])
                self.assertIsNone(local["http"])
                # The same rendered digest remains verifiable after moving the build out.
                with patch.dict(self.cfg["additional_apps"], {"weather": {"deployments": {"aws-dev": "overlays/dev"}}}):
                    external, = plan.runtime_plan(self.cfg, "weather", "local")["targets"]
                    self.assertEqual(external["image"], local["image"])
                    self.assertIsNone(external["publish_target"])
                    self.assertIsNone(external["release_file"])
                    self.assertIsNone(external["source_commit"])
                (tree / "pending").touch()
                self.assertIsNone(plan.runtime_plan(self.cfg, "weather", "local")["gitops_revision"])
                kustomization.write_text("resources: [app.yaml]\nimages:\n- name: registry.example:5000/team/weather\n"
                                         "  digest: sha256:" + "b" * 64 + "\n")
                with self.assertRaisesRegex(common.Rejected, "rendered image differs"):
                    plan.runtime_plan(self.cfg, "weather", "local")
                with patch.object(plan, "render_parent", return_value=(parent(None, "local", None)[0], [])):
                    with self.assertRaisesRegex(common.Rejected, "no GitOps binding"):
                        plan.runtime_plan(self.cfg, "weather", "local")
