from contextlib import redirect_stdout
from copy import deepcopy
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts/delivery"))
import binding_impact
import common
import flow


class BindingImpactTests(unittest.TestCase):
    profile = "clusters/local/platform"
    descriptor = "apps/weather/delivery.json"

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.base, self.current = (Path(folder.name).resolve() / name for name in ("old", "new"))
        self.root = common.load_yaml(common.ROOT / "clusters/local/root-app.yaml")
        self.child = {
            "apiVersion": "argoproj.io/v1alpha1", "kind": "Application",
            "metadata": {"name": "weather", "namespace": "argocd"},
            "spec": {"project": "default",
                     "source": {**{k: self.root["spec"]["source"][k] for k in ("repoURL", "targetRevision")},
                                "path": "apps/weather/kustomize"},
                     "destination": {"server": "https://kubernetes.default.svc", "namespace": "startup-apps"}},
        }
        standard = deepcopy(self.child)
        standard["metadata"]["name"] = "demo-api"
        standard["spec"]["source"]["path"] = "apps/demo-api/helm"
        self.children = {}
        self.cfg = json.loads(common.DEFAULT_CONFIG.read_text())
        self.cfg["additional_apps"] = {}
        for env in self.cfg["environments"].values():
            env.pop("database_profiles", None)
            env.pop("personal_http_root", None)
            env["cluster_paths"] = ["clusters/local/"]
        for tree in (self.base, self.current):
            (tree / "delivery/standard").mkdir(parents=True)
            (tree / "apps/demo-api/helm").mkdir(parents=True)
            (tree / "apps/weather/kustomize").mkdir(parents=True)
            self.save(tree, "delivery/standard/config.json", self.cfg)
            self.save(tree, self.descriptor, {"deployments": {"local": "kustomize"}})
            self.children[tree] = deepcopy([standard, self.child])
        specs = patch.object(binding_impact, "parent_specs", return_value=[("local", "root.yaml", None, None)])
        specs.start()
        self.addCleanup(specs.stop)
        render = patch.object(binding_impact, "render_parent", side_effect=self.render)
        self.render_mock = render.start()
        self.addCleanup(render.stop)

    def render(self, cfg, env, manifest, *, tree, transition):
        return deepcopy(self.root), deepcopy(self.children[tree])

    def save(self, tree, path, value):
        (tree / path).write_text(json.dumps(value))

    def require(self, tree):
        self.save(tree, self.descriptor, {"deployments": {"local": "kustomize"},
                                          "required_profiles": [self.profile]})

    def compare(self):
        return binding_impact.binding_impact(self.base, self.current)

    def test_registration_only_and_ordered_first_attachment(self):
        (self.base / self.descriptor).unlink()
        self.children[self.base].pop()
        self.children[self.current].pop()
        report = self.compare()
        self.assertEqual(report["registrations"][0]["change"], "registered")
        self.assertEqual(report["bindings"], [])
        self.children[self.current].append(self.child)
        self.assertEqual(self.compare()["bindings"][0]["changes"], ["attached"])

    def test_lost_registration_is_not_a_detachment(self):
        self.require(self.base)
        (self.current / self.descriptor).unlink()
        report = self.compare()
        self.assertEqual(report["status"], "complete")
        self.assertEqual(report["registrations"][0]["previous_required_profiles"], [self.profile])
        row, = report["bindings"]
        self.assertIn("unregistered_still_bound", row["changes"])
        self.assertTrue(row["before"]["required"])
        self.assertFalse(row["after"]["registered"])
        self.assertEqual(row["after"]["application"], "weather")

    def test_required_detachment_then_descriptor_and_directory_removed(self):
        for tree in (self.base, self.current):
            self.require(tree)
        self.children[self.current].pop()
        report = self.compare()
        self.assertEqual(report["issues"][0]["reason"], "missing_required_binding")
        self.assertIn("last_binding_removed", report["bindings"][0]["changes"])
        (self.current / self.descriptor).unlink()
        (self.current / "apps/weather/kustomize").rmdir()
        report = self.compare()
        self.assertEqual(report["status"], "complete")
        self.assertTrue(report["bindings"][0]["before"]["required"])
        self.assertIsNone(report["bindings"][0]["after"])

    def test_detachment_with_another_consumer_or_failed_root(self):
        self.children[self.current].pop()
        other = deepcopy(self.root)
        other["spec"]["source"]["path"] = "clusters/local/other"
        with patch.object(binding_impact, "parent_specs", return_value=[
                ("local", "root.yaml", None, None), ("local", "other.yaml", None, None)]):
            self.render_mock.side_effect = [(self.root, self.children[self.base]), (other, self.children[self.base]),
                                            (self.root, self.children[self.current]), (other, self.children[self.base])]
            self.assertEqual(self.compare()["bindings"][0]["changes"], ["detached"])
            self.render_mock.side_effect = [(self.root, self.children[self.base]), (other, self.children[self.base]),
                                            (self.root, self.children[self.current]), ValueError("private-input")]
            result = self.compare()
            self.assertEqual(result["status"], "unknown")
            self.assertNotIn("last_binding_removed", json.dumps(result))
            self.assertNotIn("private-input", json.dumps(result))

    def test_move_rename_and_change_project_keep_one_pair(self):
        (self.current / "apps/weather/kustomize").rename(self.current / "apps/weather/new")
        self.save(self.current, self.descriptor, {"deployments": {"local": "new"}})
        child = self.children[self.current][1]
        child["metadata"].update(name="custom-child", finalizers=["resources-finalizer.argocd.argoproj.io"])
        child["spec"]["source"]["path"] = "apps/weather/new"
        child["spec"]["project"] = "custom"
        row, = self.compare()["bindings"]
        self.assertCountEqual(row["changes"], ["application_changed", "path_changed",
                                              "project_changed", "finalizers_changed"])

    def test_invalid_path_and_repair_are_unknown_without_losing_other_deltas(self):
        self.children[self.current][1]["spec"]["source"]["path"] = "apps/weather/missing"
        for side in ("current", "base"):
            report = self.compare()
            self.assertEqual(report["status"], "unknown")
            self.assertIsNone(report["bindings"])
            self.assertEqual(report["issues"][0]["side"], side)
            self.assertEqual(report["issues"][0]["app"], "weather")
            self.base, self.current = self.current, self.base
        self.children[self.current][0]["spec"]["project"] = "new-project"
        row, = self.compare()["bindings"]
        self.assertEqual((row["app"], row["changes"]), ("demo-api", ["project_changed"]))

    def test_duplicates_and_unsupported_sources_cannot_look_clean(self):
        self.children[self.current].append(deepcopy(self.child))
        self.assertEqual(self.compare()["status"], "unknown")
        self.children[self.current].pop()
        child = self.children[self.current][1]
        child["spec"]["sources"] = [child["spec"].pop("source")]
        self.assertEqual(self.compare()["issues"][0]["reason"], "invalid_binding")

    def test_inline_registration_and_helm_values_are_not_echoed(self):
        (self.current / self.descriptor).unlink()
        self.cfg["additional_apps"]["weather"] = {"deployments": {"local": "kustomize"},
                                                  "source_check": ["echo", "private-input"]}
        self.save(self.current, "delivery/standard/config.json", self.cfg)
        self.children[self.current][0]["spec"]["source"]["helm"] = {"values": "sensitive: private-input"}
        self.children[self.current][0]["spec"]["syncPolicy"] = {"automated": {"prune": True}}
        report = self.compare()
        self.assertEqual(report["registrations"][0]["fields"], ["source_check"])
        self.assertEqual(report["bindings"][0]["changes"], ["prune_changed"])
        self.assertNotIn("private-input", json.dumps(report))

    def test_cli_missing_base_is_json_and_does_not_write_actions_outputs(self):
        output = io.StringIO()
        target = self.base / "actions"
        with patch.object(sys, "argv", ["flow.py", "impact", "--base-dir", str(self.base / "absent")]), \
                patch.dict(os.environ, GITHUB_STEP_SUMMARY=str(target), GITHUB_OUTPUT=str(target)), \
                redirect_stdout(output):
            self.assertEqual(flow.main(), 1)
        report = json.loads(output.getvalue())
        self.assertIsNone(report["bindings"])
        self.assertEqual(report["issues"][0]["side"], "base")
        self.assertFalse(target.exists())
