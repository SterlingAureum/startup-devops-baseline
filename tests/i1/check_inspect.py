"""Installation facts constrain consumers independently of declared references."""
from pathlib import Path

from fixtures import HTTP, LOCAL, PLAIN, REQUESTS, make_legacy, put, repin
from startup_devops_baseline.contracts.io import parse
from support import Installed


class Legacy(Installed):
    def setUp(self):
        super().setUp()
        self.ctx = make_legacy(self.root)
        self.target = self.ctx["repos"]["target"]
        self.repo = Path(self.target["path"])

    def selection(self, root, instance="echo-api-dev", cluster="aws", tracks=True):
        return dict(root=root, instance=instance, cluster=cluster,
                    commit=self.target["commit"], tracks=tracks)

    def test_L01_demo_requires_installation(self):
        self.verify(self.ctx, REQUESTS["L01"], "unknown", "installation_unconfirmed")

    def test_L02_inspect_echo_consumers(self):
        p = self.invoke("inspect", "--repo", self.repo, "--revision", self.target["commit"],
                        "--app", "echo-api", "--output", "json")
        self.assertEqual((p.returncode, p.stderr), (0, b""))
        view = parse(p.stdout)
        self.assertEqual({e["root"] for e in view["entries"]}, {LOCAL, HTTP})
        self.assertEqual(view["excluded"], [PLAIN])
        self.assertEqual(view["installation"], "unconfirmed")
        self.assertTrue(all(e["engine"] == "kustomize" and len(e["objects"]) == 2 for e in view["entries"]))
        self.assertNotIn("decision", view)
        self.verify(self.ctx, REQUESTS["L02"], "unknown", "installation_unconfirmed")

    def test_L03_overlay_without_echo(self):
        self.ctx["legacy"]["installed"] = [self.selection(PLAIN)]
        self.verify(self.ctx, REQUESTS["L03"], "blocked", "instance_not_attached")

    def test_L04_same_namespace_distinct_clusters(self):
        self.ctx["legacy"]["installed"] = [self.selection(LOCAL, "echo-api-local", "kind"),
                                             self.selection(HTTP)]
        self.verify(self.ctx, REQUESTS["L04"], "blocked", "scope_exceeded")

    def test_L05_pinned_local_consumer(self):
        fixed = self.selection(LOCAL, "echo-api-local", "kind", False)
        put(self.repo / "apps/echo-api/notes.txt", "new revision")
        repin(self.ctx)
        self.ctx["legacy"]["installed"] = [fixed, self.selection(HTTP)]
        result = self.verify(self.ctx, REQUESTS["L05"], "unknown", "source_not_proven")
        self.assertEqual(result["snapshots"][1]["commit"], fixed["commit"])

    def test_L06_same_cluster_duplicate_owner(self):
        self.ctx["legacy"]["installed"] = [self.selection(p, "demo-api-dev") for p in (PLAIN, HTTP)]
        self.verify(self.ctx, REQUESTS["L06"], "blocked", "multiple_owners")
