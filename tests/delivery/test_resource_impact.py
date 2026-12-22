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
import binding_impact
import common
import flow
import render_diff
import resource_impact


def document(kind, name, api="v1", **fields):
    return {"kind": kind, "apiVersion": api, "metadata": {"name": name}, **fields}


def manifest(*docs):
    return yaml.safe_dump_all(docs, sort_keys=False)


class RenderDiffTests(unittest.TestCase):
    def compare(self, old, new):
        return render_diff.resource_changes(*(render_diff.objects(manifest(*docs), "apps") for docs in (old, new)))

    def test_scope_default_namespace_version_and_order(self):
        ns = document("Namespace", "apps")
        deployment = document("Deployment", "demo", "apps/v1")
        updated = deepcopy(deployment)
        updated["metadata"]["namespace"] = "apps"
        self.assertEqual(self.compare([ns, deployment], [updated, ns]), [])
        updated["apiVersion"] = "apps/v1beta1"
        change, = self.compare([deployment], [updated])
        self.assertEqual(change["fields"], [{"path": "apiVersion", "change": "modified"}])
        updated["metadata"]["namespace"] = "elsewhere"
        self.assertCountEqual([c["change"] for c in self.compare([deployment], [updated])], ["removed", "added"])
        self.assertIsNone(self.compare([], [ns])[0]["namespace"])

    def test_unknown_scope_or_duplicate_cannot_be_paired(self):
        secret = document("Secret", "name")
        for docs in ([secret, secret], [document("Thing", "name", "custom.test/v1")]):
            with self.assertRaises(common.Rejected):
                self.compare([], docs)

    def test_sensitive_keys_and_values_never_enter_the_diff(self):
        old = [document("Secret", "access", data={"private-key": "private-old"}),
               document("ConfigMap", "settings", data={"private-key": "private-old"})]
        new = deepcopy(old)
        for doc in new:
            doc["data"]["private-key"] = "private-new"
            doc["metadata"]["annotations"] = {"private-label": "private-new"}
        changes = self.compare(old, new)
        self.assertNotIn("private-", json.dumps(changes))
        self.assertEqual(len(changes), 2)
        for item in changes:
            self.assertEqual([f["path"] for f in item["fields"]], ["data", "metadata.annotations"])

    def test_service_removal_scaling_image_and_readiness_are_distinct(self):
        app = document("Deployment", "weather", "apps/v1", spec={
            "replicas": 1, "template": {"spec": {"containers": [{"name": "server", "image": "a"}]}}})
        service = document("Service", "weather")
        self.assertIn("verify_traffic", resource_impact.recommend(self.compare([app, service], [app]), []))
        changed = deepcopy(app)
        changed["spec"].update(replicas=3, minReadySeconds=5)
        container = changed["spec"]["template"]["spec"]["containers"][0]
        container.update(image="private-image", env=[{"name": "TOKEN", "value": "private-input"}])
        changes = self.compare([app], [changed])
        self.assertNotIn("private-", json.dumps(changes))
        self.assertTrue({"verify_capacity", "verify_readiness", "verify_image"}.issubset(
            resource_impact.recommend(changes, [])))

    def test_local_references_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            tree = Path(tmp).resolve()
            for ref in ("https://example.invalid/base", "../external", "missing"):
                (tree / "kustomization.yaml").write_text(yaml.safe_dump({"resources": [ref]}))
                with self.assertRaises(common.Rejected):
                    render_diff.local_kustomization(tree, tree, set())

    def test_ci_uses_the_route_outputs_without_reclassifying_or_changing_gates(self):
        route = flow.classify(["apps/demo-api/helm/templates/service.yaml"], common.config())
        fields = {key: json.dumps(value) for key, value in route.items()}
        fields["application_id"] = "demo-api"
        with patch.dict(os.environ, DELIVERY_IMPACT_ROUTE=json.dumps(fields)), patch.object(flow, "classify") as mock:
            plan = flow.preview_plan(Path("no-git-tree"))
        mock.assert_not_called()
        self.assertEqual(plan["source"], "pr_route")
        self.assertEqual(plan["runtime_targets"], [])
        self.assertEqual(plan["environments"], route["environments"])
        workflow = yaml.safe_load((common.ROOT / ".github/workflows/delivery-validate.yaml").read_text())
        steps = workflow["jobs"]["unit"]["steps"]
        preview, = [s for s in steps if "impact --resources" in s.get("run", "")]
        self.assertTrue(preview["continue-on-error"])
        self.assertEqual(preview["if"], "github.event_name == 'pull_request'")
        self.assertIn("needs.route.outputs", preview["env"]["DELIVERY_IMPACT_ROUTE"])
        self.assertEqual(workflow["permissions"], {"contents": "read"})


@unittest.skipUnless(shutil.which("helm") and shutil.which("kubectl"), "local render tools required")
class ResourcePreviewTests(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.base, self.current = [Path(work.name).resolve() / x for x in ("old", "new")]
        self.profile = "clusters/local/platform"
        self.release = "apps/demo-api/helm"
        self.t1 = "templates/http/1.0.0"
        self.t2 = "templates/http/1.1.0"
        root = common.load_yaml(common.ROOT / "clusters/local/root-app.yaml")
        root["spec"]["source"].pop("helm", None)
        cfg = json.loads(common.DEFAULT_CONFIG.read_text())
        cfg["additional_apps"] = {}
        self.put("delivery/standard/config.json", json.dumps(cfg))
        self.put("clusters/local/root-app.yaml", manifest(root))
        self.put(self.profile + "/Chart.yaml", "apiVersion: v2\nname: root\nversion: 1.0.0\n")
        self.put(self.release + "/Chart.yaml", "apiVersion: v2\nname: demo\nversion: 1.0.0\n")
        self.put(self.release + "/templates/cm.yaml", manifest(document("ConfigMap", "demo", data={"key": "a"})))
        self.put(self.t1 + "/kustomization.yaml", "resources: [app.yaml]\n")
        self.put(self.t1 + "/app.yaml", manifest(document("Deployment", "app", "apps/v1", spec={"replicas": 1})))
        self.children = []
        for app in ("demo-api", "one", "two"):
            path = self.release
            if app != "demo-api":
                path = f"apps/{app}/kustomize"
                self.put(f"apps/{app}/delivery.json", json.dumps({"deployments": {"local": "kustomize"}}))
                self.put(path + "/kustomization.yaml", f"namePrefix: {app}-\nresources: [../../../{self.t1}]\n")
            child = document("Application", app, "argoproj.io/v1alpha1", spec={
                "project": "default", "source": dict(root["spec"]["source"], path=path),
                "destination": {"server": "https://kubernetes.default.svc", "namespace": "startup-apps"}})
            child["metadata"]["namespace"] = "argocd"
            self.children.append(child)
        self.entry = self.profile + "/templates/children.yaml"
        self.put(self.entry, manifest(*self.children))
        shutil.copytree(self.current, self.base)
        # Keep both trees' real Root, Helm and Kustomize renders. Limit the fixture to local.
        specs = patch.object(binding_impact, "parent_specs",
                             return_value=[("local", "clusters/local/root-app.yaml", None, None)])
        specs.start()
        self.addCleanup(specs.stop)

    def put(self, path, text):
        destination = self.current / path
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_text(text)

    def preview(self, count):
        plan = {"standard_app": "demo-api", "environments": ["local"], "additional_tasks": [],
                "runtime_targets": ["local"]}
        data = resource_impact.resource_impact(self.base, self.current, plan=plan)
        self.assertEqual(data["status"], "unknown" if count is None else "complete", data["issues"])
        self.assertEqual(data["resources"]["changed_targets"], count)
        return data

    def test_unused_new_template_shared_edit_and_one_opt_in(self):
        shutil.copytree(self.current / self.t1, self.current / self.t2)
        before = (self.current / self.t1 / "app.yaml").read_text()
        changed = before.replace("replicas: 1", "replicas: 3")
        self.put(self.t2 + "/app.yaml", changed)
        self.put(self.t1 + "/app.yaml", before + "# comment only\n")
        self.assertEqual(self.preview(0)["resources"]["targets"], [])
        self.put(self.t1 + "/app.yaml", changed)
        rows = self.preview(2)["resources"]["targets"]
        self.assertEqual({r["app"] for r in rows}, {"one", "two"})
        self.assertFalse(any(r["runtime_selected"] for r in rows))
        self.put(self.t1 + "/app.yaml", before)
        self.put("apps/one/kustomize/kustomization.yaml", f"namePrefix: one-\nresources: [../../../{self.t2}]\n")
        row, = self.preview(1)["resources"]["targets"]
        self.assertEqual(row["app"], "one")
        self.assertIn("verify_capacity", row["recommended"])

    def test_effective_helm_overrides_are_compared_and_hidden_in_both_formats(self):
        body = "apiVersion: v1\nkind: ConfigMap\nmetadata: {name: demo}\ndata:\n  key: {{ .Values.setting | quote }}\n"
        self.put(self.release + "/templates/cm.yaml", body)
        for tree, setting in ((self.base, "private-old"), (self.current, "private-new")):
            (tree / self.release / "templates/cm.yaml").write_text(body)
            self.children[0]["spec"]["source"]["helm"] = {"valuesObject": {"setting": setting}}
            (tree / self.entry).write_text(manifest(*self.children))
        report = self.preview(1)
        row, = report["resources"]["targets"]
        self.assertEqual((row["renderer"], row["runtime_selected"]), ("helm", True))
        stream = io.StringIO()
        resource_impact.write_summary(report, stream)
        self.assertIn("ConfigMap/demo", stream.getvalue())
        self.assertNotIn("private-", stream.getvalue() + json.dumps(report))

    def test_failed_render_and_repair_do_not_create_additions_or_removals(self):
        self.put("apps/one/kustomize/kustomization.yaml", "resources: [private-missing]\n")
        for side in ("current", "base"):
            data = self.preview(None)
            self.assertEqual(data["issues"][0]["side"], side)
            self.assertNotIn("private-missing", json.dumps(data))
            self.assertIsNone(data["resources"]["targets"][0]["changes"])
            self.base, self.current = self.current, self.base

    def test_unregister_and_handoff_are_separate_from_object_changes(self):
        (self.current / "apps/one/delivery.json").unlink()
        self.children[1]["metadata"]["name"] = "new-manager"
        self.put(self.entry, manifest(*self.children))
        row, = self.preview(0)["resources"]["targets"]
        self.assertIn("unregistered_still_bound", row["binding_changes"])
        self.assertIn("review_ownership", row["recommended"])
        self.assertEqual(row["before_count"], row["after_count"])

    def test_duplicate_owners_in_one_profile_are_unknown(self):
        self.put("apps/two/kustomize/kustomization.yaml", f"namePrefix: one-\nresources: [../../../{self.t1}]\n")
        report = self.preview(None)
        self.assertEqual({x["app"] for x in report["issues"]}, {"one", "two"})
        self.assertEqual({x["reason"] for x in report["issues"]}, {"resource_conflict"})
