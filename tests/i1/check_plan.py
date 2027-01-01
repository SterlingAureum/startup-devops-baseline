"""Preview an actual diff. Expected identities come from the fixture design."""
from copy import deepcopy

from fixtures import (BLUE, BUILD, GREEN, IMAGE, NEW, OLD, REQUESTS, make_dev, proposal,
                      put, repin, target_path)
from support import Installed, checksum


class Dev(Installed):
    def setUp(self):
        super().setUp()
        self.ctx = make_dev(self.root)
        self.blue = target_path(self.ctx)
        self.state = self.ctx["state"][BLUE]

    def outcome(self, case, decision, reason=None):
        return self.verify(self.ctx, REQUESTS[case], decision, reason)

    def check_delta(self, report, instance, filename, bindings, *, scale=False):
        summary = report["summary"]
        path = self.ctx["state"][instance]["path"] + "/" + filename
        self.assertEqual(summary["target"], dict(role="dev", repository="delivery-nonprod",
                                                branch="dev", path=path))
        delta = (dict(field="replicas", before="2", after="4") if scale else
                 dict(field="image", before=IMAGE + "@" + OLD, after=IMAGE + "@" + NEW))
        self.assertEqual(summary["changes"], [delta])
        ns = self.ctx["state"][instance]["namespace"]
        objects = [dict(object=f"lab-dev/{ns}/apps/Deployment/{name}", container=box, **delta)
                   for name, box in bindings]
        self.assertEqual(summary["change_digest"], checksum(objects))

    def test_D01_helm_two_bindings(self):
        report = self.outcome("D01", "ready")
        self.check_delta(report, BLUE, "values/release.yaml",
                         [(BLUE, "main"), (BLUE + "-worker", "consumer")])

    def test_D02_kustomize(self):
        report = self.outcome("D02", "ready")
        self.check_delta(report, GREEN, "kustomization.yaml", [(GREEN + "-http", "main")])

    def test_D03_authorized_scale(self):
        self.ctx["repos"].pop("source")
        self.check_delta(self.outcome("D03", "ready"), BLUE, "values/target.yaml",
                         [(BLUE, None)], scale=True)

    def test_D04_unauthorized_scale(self):
        self.ctx["policy"].update(principal="developer", actions=["deliver"])
        self.outcome("D04", "blocked", "action_not_authorized")

    def test_D05_same_file_second_field(self):
        proposal(self.ctx, extra=lambda _, f: put(f, dict(image=dict(repository=IMAGE, digest=NEW), replicas=5)))
        self.outcome("D05", "blocked", "source_field_out_of_scope")

    def test_D06_governance_change(self):
        proposal(self.ctx, extra=lambda repo, _: put(repo / ".github/CODEOWNERS", "* @team"))
        self.outcome("D06", "blocked", "write_path_out_of_scope")

    def test_D07_second_instance(self):
        green = target_path(self.ctx, GREEN) / "kustomization.yaml"
        proposal(self.ctx, extra=lambda *_: put(green, green.read_text().replace(OLD, NEW)))
        self.outcome("D07", "blocked", "scope_exceeded")

    def test_D08_worker_does_not_follow(self):
        path = self.blue / "chart/templates/worker.yaml"
        put(path, path.read_text().replace('{{ required "image digest" .Values.image.digest }}', OLD))
        repin(self.ctx)
        self.outcome("D08", "blocked", "image_binding_incomplete")

    def test_D09_missing_build(self):
        self.ctx.pop("builds")
        self.outcome("D09", "unknown", "source_not_proven")

    def test_D10_source_proven_but_different(self):
        self.ctx["builds"][BUILD]["source_commit"] = "1" * 40
        self.outcome("D10", "blocked", "source_mismatch")

    def test_D11_already_desired(self):
        put(self.blue / "values/release.yaml", dict(image=dict(repository=IMAGE, digest=NEW)))
        repin(self.ctx)
        report = self.outcome("D11", "noop", "already_desired")
        self.assertEqual(report["summary"]["changes"], [])
        self.assertEqual(report["summary"]["change_digest"], checksum([]))

    def test_D12_empty_diff_wrong_image(self):
        proposal(self.ctx, change_image=False)
        self.outcome("D12", "blocked", "target_not_affected")

    def test_D13_rendered_hpa(self):
        put(self.blue / "chart/templates/hpa.yaml", dict(apiVersion="autoscaling/v2",
            kind="HorizontalPodAutoscaler", metadata=dict(name="web-autoscaler"),
            spec=dict(maxReplicas=6, scaleTargetRef=dict(apiVersion="apps/v1", name=BLUE, kind="Deployment"))))
        repin(self.ctx)
        self.outcome("D13", "blocked", "capacity_not_owned")

    def test_D14_missing_revision(self):
        self.ctx["repos"]["target"]["path"] = str(self.root / "missing")
        self.outcome("D14", "unknown", "snapshot_unavailable")

    def test_D15_busy_instance(self):
        self.state["occupied"] = True
        self.outcome("D15", "blocked", "instance_occupied")

    def test_D16_unsynchronized(self):
        self.state.pop("synced_commit")
        self.outcome("D16", "unknown", "baseline_unconfirmed")

    def test_D17_invalid_template(self):
        put(self.blue / "chart/templates/worker.yaml", "{{ broken")
        repin(self.ctx)
        self.outcome("D17", "unknown", "render_unresolved")

    def test_D18_wrong_tree(self):
        self.ctx["repos"]["target"]["tree"] = "9" * 40
        self.outcome("D18", "blocked", "snapshot_mismatch")

    def test_D19_tool_revision(self):
        first = self.outcome("D01", "ready")
        self.ctx["tool_revision"] = "test-v2"
        second = self.outcome("D19", "ready")
        self.check_delta(second, BLUE, "values/release.yaml",
                         [(BLUE, "main"), (BLUE + "-worker", "consumer")])
        self.assertNotEqual(first["review_digest"], second["review_digest"])
        a, b = first["summary"], second["summary"]
        self.assertNotEqual(a.pop("tool_digest"), b.pop("tool_digest"))
        self.assertEqual(a, b)

    def test_relocated_app_and_new_build(self):
        app, build = "invoice", "900.4/invoice"
        ctx = make_dev(self.root / "alt", app=app, build=build, prefix="content", namespace="finance")
        request = deepcopy(REQUESTS["D01"])
        request["selection"]["build_id"] = build
        report = self.verify(ctx, request, "ready")
        self.assertTrue(report["summary"]["target"]["path"].startswith("content/helm/invoice/"))
        self.assertIn("/invoice@", report["summary"]["changes"][0]["after"])

    def test_hidden_effect_on_other_fields(self):
        path = self.blue / "chart/templates/worker.yaml"
        put(path, path.read_text().replace("replicas: 1",
            'replicas: {{ if eq .Values.image.digest "' + NEW + '" }}2{{ else }}1{{ end }}'))
        repin(self.ctx)
        self.outcome("D01", "blocked", "effective_field_out_of_scope")

    def test_explicit_candidate_same_objects_as_generated(self):
        first = self.outcome("D01", "ready")
        proposal(self.ctx)
        second = self.outcome("D01", "ready")
        self.assertNotEqual(first["review_digest"], second["review_digest"])
        self.assertEqual(first["summary"]["change_digest"], second["summary"]["change_digest"])

    def test_capacity_policy(self):
        self.state["maximum"] = 3
        self.outcome("D03", "blocked", "capacity_out_of_range")
        self.state["hpa"] = True
        self.outcome("D03", "blocked", "capacity_not_owned")
        self.state.update(hpa=False, capacity_targets=[BLUE, BLUE + "-worker"])
        self.outcome("D03", "blocked", "capacity_not_owned")


class Deferred(Installed):
    def unsupported(self, case):
        report = self.verify({}, REQUESTS[case], "unknown", "unsupported_in_i1")
        self.assertEqual(report["snapshots"], [])

    def test_F01_promote(self):
        self.unsupported("F01")

    def test_P01_prepare(self):
        self.unsupported("P01")

    def test_P04_activate(self):
        self.unsupported("P04")

    def test_P08_recover(self):
        self.unsupported("P08")
