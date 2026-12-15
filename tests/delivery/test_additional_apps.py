from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts/delivery"))
import additional_apps
import common
import flow


class AdditionalAppTests(unittest.TestCase):
    def setUp(self):
        self.cfg = common.config()
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.cfg["additional_apps"] = {}
        for name in ("echo-api", "other"):
            (self.root / "apps" / name / "deploy").mkdir(parents=True)
            self.cfg["additional_apps"][name] = {
                "source_check": ["docker", "build", "."], "deployments": {"aws-dev": "deploy"}
            }

    def route(self, paths, full=False):
        with patch.object(common, "ROOT", self.root):
            return flow.classify(paths, self.cfg, full)

    def test_deployment_only_routes_manifests_and_shared_inputs_without_source_jobs(self):
        self.cfg["additional_apps"] = {"weather": {"deployments": {"aws-dev": "dev", "aws-test": "test"}}}
        for folder in ("dev", "test"):
            (self.root / "apps/weather" / folder).mkdir(parents=True)
        both = [{"app": "weather", "environment": env} for env in ("aws-dev", "aws-test")]
        for paths, expected in ((["apps/weather/delivery.json"], both),
                                (["apps/weather/dev/workload.yaml"], both[:1]),
                                (["apps/weather/base/service.yaml"], both),
                                (["scripts/delivery/flow.py"], both),
                                ([additional_apps.LIMIT_RANGE], both), ([], both),
                                (["docs/guide.md"], [])):
            with self.subTest(paths=paths):
                route = self.route(paths, full=not paths)
                self.assertEqual(route["additional_tasks"], expected)
                self.assertEqual(route["bindings"], bool(expected))
                self.assertEqual(route["publish_apps"], [])

    def test_deployment_only_cannot_build_or_request_publication(self):
        app = "echo-api"
        entry = self.cfg["additional_apps"][app]
        del entry["source_check"]
        with patch.object(common, "ROOT", self.root), patch.object(additional_apps, "run") as run, \
                patch.object(additional_apps, "render_deployment") as render:
            additional_apps.check(self.cfg, app, "aws-dev")
            render.assert_called_once_with(self.root / "apps/echo-api/deploy")
            for tag in (None, "pr-image"):
                with self.assertRaisesRegex(common.Rejected, "--environment"):
                    additional_apps.check(self.cfg, app, image_tag=tag)
            with self.assertRaisesRegex(common.Rejected, "publish-enabled"):
                flow.classify([], self.cfg, full_checks=True, publish_app=app)
            run.assert_not_called()

    def test_only_omitted_source_check_without_publish_selects_deployment_only(self):
        entry = self.cfg["additional_apps"]["echo-api"]
        for value in (None, [], "", ["docker", ""], False):
            with self.subTest(value=value), self.assertRaisesRegex(common.Rejected, "source_check"):
                entry["source_check"] = value
                self.route([])
        del entry["source_check"]
        entry["publish"] = {"environment": "aws-dev"}
        with self.assertRaisesRegex(common.Rejected, "publish requires source_check"):
            self.route([])
        del entry["publish"]
        del entry["deployments"]
        with self.assertRaisesRegex(common.Rejected, "at least one deployment"):
            self.route([])

    def test_digest_only(self):
        route = self.route(["apps/echo-api/deploy/workload.yaml"])
        self.assertEqual(route["additional_tasks"], [{"app": "echo-api", "environment": "aws-dev"}])
        self.assertFalse(any(route[key] for key in ("tests", "render", "iac", "platform", "application")))

    def test_mixed_changes_are_additive(self):
        route = self.route(["apps/echo-api/src/server.py", "apps/other/deploy/service.yaml",
                            "infra/terraform/main.tf", "apps/demo-api/src/main.py"])
        self.assertTrue(route["tests"] and route["iac"] and route["application"])
        self.assertEqual(route["additional_tasks"], [{"app": "echo-api"}, {"app": "other", "environment": "aws-dev"}])

    def test_full_and_policy_changes(self):
        self.assertEqual(len(self.route([], True)["additional_tasks"]), 4)
        tasks = self.route([additional_apps.LIMIT_RANGE])["additional_tasks"]
        self.assertEqual(len(tasks), 2)
        self.assertTrue(all("environment" in task for task in tasks))
        self.assertTrue(self.route(["apps/unregistered/Dockerfile"])["iac"])

    def test_scan_only_direct_source_changes_for_container_apps(self):
        for name in ("echo-api", "other"):
            (self.root / "apps" / name / "Dockerfile").touch()

        def scans(paths):
            return {row["app"] for row in self.route(paths)["additional_tasks"] if row.get("scan_image")}

        self.assertEqual(scans(["apps/echo-api/src/main.py", "apps/other/Dockerfile"]), {"echo-api", "other"})
        self.assertEqual(scans(["apps/echo-api/deploy/workload.yaml", "apps/other/.dockerignore"]), {"other"})
        for path in ("docs/guide.md", "scripts/delivery/flow.py", "apps/echo-api/deploy/workload.yaml"):
            self.assertEqual(scans([path]), set())

    def test_default_build_reused_and_custom_hook_preserved(self):
        app = "echo-api"
        directory = self.root / "apps" / app
        build = ["docker", "build", "--platform", "linux/amd64", "--tag", "pr-image", "."]
        with patch.object(common, "ROOT", self.root), patch.object(additional_apps, "run") as run:
            additional_apps.check(self.cfg, app, image_tag="pr-image")
            run.assert_called_once_with(build, cwd=directory)
            run.reset_mock()
            hook = ["bash", "ci/check.sh"]
            self.cfg["additional_apps"][app]["source_check"] = hook
            additional_apps.check(self.cfg, app, image_tag="pr-image")
            self.assertEqual([call.args[0] for call in run.call_args_list], [hook, build])
            run.reset_mock()
            additional_apps.check(self.cfg, app)
            run.assert_called_once_with(hook, cwd=directory)

    def test_deployment_minimum_and_image_reference(self):
        container = {"name": "echo-api", "image": "test/echo@sha256:" + "1" * 64,
                     "resources": {"requests": {"memory": "24Mi"}}}
        doc = {"kind": "Deployment", "metadata": {"name": "echo-api", "namespace": "startup-apps"},
               "spec": {"template": {"spec": {"containers": [container]}}}}
        policy = common.load_yaml(common.repo_path(additional_apps.LIMIT_RANGE))
        with self.assertRaisesRegex(common.Rejected, "24Mi below minimum 32Mi"):
            additional_apps.check_deployments([doc], policy)
        container["resources"]["requests"]["memory"] = "33554432"
        additional_apps.check_deployments([doc], policy)
        container["image"] = "test/echo:latest"
        with self.assertRaisesRegex(common.Rejected, "digest"):
            additional_apps.check_deployments([doc], policy)
