"""Exercise publication checks on isolated Git repositories, including staged snapshots."""
from contextlib import redirect_stderr, redirect_stdout
import io
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts/delivery"))
import template_integrity as integrity


SAMPLE = Path(__file__).resolve().parents[2] / "delivery/examples/template-integrity/sample"
HELM = "templates/helm/http-service/1.0.0"
BASE = "templates/kustomize/http-service/1.0.0"
COMPONENT = "components/kustomize/echo-format/1.0.0"
T2 = "templates/helm/http-service/1.1.0"


def lock(asset):
    return integrity.LOCKS + asset + ".json"


class TemplateIntegrityTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.repo = Path(temp.name).resolve()
        self.git("init", "-q")
        self.empty = self.commit()
        shutil.copytree(SAMPLE, self.repo, dirs_exist_ok=True)
        self.first = self.commit()

    def git(self, *args):
        return subprocess.check_output(["git", "-c", "user.name=Fixture", "-c", "user.email=tests@example.invalid",
                                        "-c", "core.autocrlf=false", "-c", "commit.gpgsign=false", *args],
                                       cwd=self.repo, text=True).strip()

    def commit(self):
        self.git("add", "-f", "-A")
        self.git("commit", "-qm", "fixture", "--allow-empty")
        return self.git("rev-parse", "HEAD")

    def compare(self, **kw):
        self.git("add", "-f", "-A")
        opts = {"head": None, "base": self.first, **kw}
        return integrity.inspect(self.repo, "compare", **opts)

    def rejected(self, reason, **kw):
        result = self.compare(**kw)
        self.assertEqual(result["status"], "rejected", result)
        self.assertIn(reason, [issue["reason"] for issue in result["issues"]])
        return result["issues"]

    def change(self, path, old, new):
        file = self.repo / path
        text = file.read_text()
        self.assertIn(old, text)
        file.write_text(text.replace(old, new))

    def new_version(self):
        shutil.copytree(self.repo / HELM, self.repo / T2)
        self.change(T2 + "/Chart.yaml", "1.0.0", "1.1.0")
        self.git("add", "-A")

    def rewrite_records(self):
        # Model a candidate that changes the content and recomputes all its own records.
        self.git("add", "-A")
        records = integrity.snapshot(self.repo, None).records
        for asset, record in records.items():
            (self.repo / lock(asset)).parent.mkdir(parents=True, exist_ok=True)
            (self.repo / lock(asset)).write_text(json.dumps(record, indent=2) + "\n")

    def test_empty_repository_and_unpublished_inputs(self):
        self.assertEqual(integrity.inspect(self.repo, "scan", head=self.empty)["status"], "empty")
        self.assertEqual(self.compare(base=self.empty, head=self.empty)["status"], "empty")
        self.change("apps/echo-api/prod/helm/env/values.yaml", "replicas: 5", "replicas: 6")
        self.change("apps/echo-api/prod/kustomize/env/20-replicas.yaml", "replicas: 5", "replicas: 6")
        self.assertEqual(self.compare()["status"], "unchanged")

    def test_reference_digests_and_worktree_independence(self):
        expected = json.loads((self.repo / lock(HELM)).read_text())
        self.assertEqual(expected["closure_sha256"],
                         "sha256:86e43a04e7f87bc5ecf4326dacfad473fbfd60a551f4169fe29929ebbd739518")
        self.change(HELM + "/values.yaml", "replicas: 1", "replicas: 7")
        (self.repo / HELM / "cache").write_bytes(b"untracked")
        for head in ("HEAD", None):
            result = integrity.inspect(self.repo, "scan", head=head)
            self.assertEqual(result["status"], "consistent")
            self.assertIn(expected, result["assets"])
        self.rejected("published_content_changed")

    def test_record_prints_only_new_data_and_never_edits_the_index(self):
        self.new_version()
        self.rejected("missing_record")
        before = self.git("write-tree")
        out = io.StringIO()
        args = ["--repo", str(self.repo), "record", "--staged", "--base", "HEAD", "--id", T2]
        with redirect_stdout(out):
            self.assertEqual(integrity.main(args), 0)
        self.assertEqual(self.git("write-tree"), before)
        self.assertEqual(json.loads(out.getvalue())["id"], T2)
        path = self.repo / lock(T2)
        self.assertFalse(path.exists())
        path.write_text(out.getvalue())
        result = self.compare()
        self.assertEqual((result["status"], result["added"]), ("review_required", [T2]))
        for asset in (HELM, T2):
            empty = io.StringIO()
            with redirect_stdout(empty), redirect_stderr(io.StringIO()):
                self.assertEqual(integrity.main(args[:-1] + [asset]), 1)
            self.assertFalse(empty.getvalue())

    def test_recomputed_records_do_not_authorize_source_or_dependency_edits(self):
        self.change(COMPONENT + "/format.yaml", "value: plain", "value: json")
        self.rewrite_records()
        rewritten = self.commit()
        self.assertEqual(integrity.inspect(self.repo, "scan")["status"], "consistent")
        problems = self.rejected("published_content_changed", head=rewritten)
        self.assertIn({"id": BASE, "side": "head", "reason": "published_dependency_changed"}, problems)
        self.rejected("historical_mismatch", base=rewritten, retained=[self.first])

    def test_comment_mode_and_record_bytes_are_protected(self):
        path = self.repo / HELM / "values.yaml"
        original = path.read_bytes()
        path.write_bytes(original + b"# docs only\n")
        self.rejected("published_content_changed")
        path.write_bytes(original)
        self.git("add", "-A")
        self.git("update-index", "--chmod=+x", HELM + "/values.yaml")
        result = integrity.inspect(self.repo, "compare", base=self.first, head=None)
        self.assertIn("published_content_changed", {x["reason"] for x in result["issues"]})
        record = self.repo / lock(HELM)
        record.write_bytes(record.read_bytes() + b"\n")
        self.rejected("published_record_changed")

    def test_unreferenced_deletion_and_version_reuse(self):
        self.new_version()
        self.rewrite_records()
        published = self.commit()
        shutil.rmtree(self.repo / T2)
        (self.repo / lock(T2)).unlink()
        deleted = self.commit()
        self.rejected("published_version_removed", base=published)
        self.rejected("previously_published_id", base=deleted, head=published)
        self.rejected("reserved_version", base=self.first, head=published, retained=[published])

    def test_invalid_base_does_not_become_a_new_release_or_silent_repair(self):
        (self.repo / lock(BASE)).unlink()
        damaged = self.commit()
        problems = self.rejected("missing_record", base=damaged, head=self.first)
        self.assertEqual(problems[0]["side"], "base")
        self.assertEqual(integrity.inspect(self.repo, "record", base=damaged, head=self.first,
                                           asset_id=BASE)["status"], "rejected")
        self.assertEqual(self.compare(base=self.first, head=self.first)["status"], "unchanged")

    def test_concurrent_version_and_first_import(self):
        self.new_version()
        self.rewrite_records()
        issued = self.commit()
        self.assertEqual(self.compare(authority=issued)["status"], "review_required")
        self.rejected("unknown_import", authority=self.first)
        self.change(T2 + "/values.yaml", "replicas: 1", "replicas: 7")
        self.rewrite_records()
        self.assertEqual(self.compare()["status"], "review_required")
        self.rejected("published_content_changed", base=issued)
        self.rejected("authority_mismatch", authority=issued)

    def test_corrupt_duplicate_and_orphan_records(self):
        record = self.repo / lock(HELM)
        old = record.read_text()
        for bad in ("{", old.replace("{", '{"id":"x",', 1), old.replace('"schema_version": 1', '"schema_version": true')):
            record.write_text(bad)
            self.rejected("record_mismatch" if "true" in bad else "invalid_record")
        record.write_text(old)
        (self.repo / lock(T2)).write_text(old)
        self.rejected("orphan_record")

    def test_missing_history_and_invalid_authority_cannot_clear_new_id(self):
        self.new_version()
        self.rewrite_records()
        self.rejected("empty_revision", authority="")
        with tempfile.TemporaryDirectory() as folder:
            shallow = Path(folder).resolve()
            self.git("clone", "-q", "--depth=1", self.repo.as_uri(), str(shallow))
            shutil.copytree(self.repo / T2, shallow / T2)
            shutil.copyfile(self.repo / lock(T2), shallow / lock(T2))
            self.git("-C", str(shallow), "add", "-f", "-A")
            result = integrity.inspect(shallow, "compare", base="HEAD", head=None)
            self.assertEqual(result["issues"][0]["reason"], "incomplete_publication_history")

    def test_symlinks_lfs_and_gitlinks(self):
        path = self.repo / BASE / "extra"
        path.symlink_to("deployment.yaml")
        self.rejected("unsupported_mode")
        path.unlink()
        path.write_text("version https://git-lfs.github.com/spec/v1\n")
        self.rejected("lfs_pointer")
        path.unlink()
        self.git("add", "-A")
        self.git("update-index", "--add", "--cacheinfo", f"160000,{self.first},{BASE}/submodule")
        report = integrity.inspect(self.repo, "scan", head=None)
        self.assertEqual(report["issues"][0]["reason"], "unsupported_mode")

    def test_case_collision_noncanonical_and_floating_version(self):
        self.git("config", "core.ignorecase", "false")
        blob = self.git("rev-parse", f"HEAD:{BASE}/service.yaml")
        self.git("update-index", "--add", "--cacheinfo", f"100644,{blob},{BASE}/SERVICE.yaml")
        self.assertEqual(integrity.inspect(self.repo, "scan", head=None)["issues"][0]["reason"], "ambiguous_path")
        for name in ("templates/helm/app/latest/Chart.yaml", "templates/helm/app/1.0/Chart.yaml",
                     "Templates/helm/app/1.0.0/Chart.yaml", BASE + "/../file", BASE + "/file name"):
            with self.subTest(name=name), self.assertRaises(integrity.Invalid):
                integrity.managed_path(name.encode())

    def test_kustomize_cycles_remote_inputs_and_external_patches(self):
        path = self.repo / BASE / "kustomization.yaml"
        original = path.read_text()
        for content, error in [
                ("resources: [https://example.invalid/base]\n", "nonlocal_reference"),
                ("resources: [../../../../../elsewhere]\n", "reference_outside_repository"),
                ("resources: [../latest]\n", "unknown_versioned_dependency"),
                ("generators: [plugin.yaml]\n", "unsupported_kustomize_field"),
                ("patches: [{path: ../external.yaml}]\n", "missing_or_external_file"),
                ("configMapGenerator: [{name: config, files: [key=../external]}]\n", "missing_or_external_file"),
                ("resources: []\nresources: []\n", "invalid_manifest")]:
            with self.subTest(error=error):
                path.write_text(content)
                self.rejected(error)
        path.write_text(original)
        (self.repo / COMPONENT / "kustomization.yaml").write_text(
            f"kind: Component\nresources: [../../../../{BASE}]\n")
        self.rejected("dependency_cycle")

    def test_local_generator_files_and_transitive_dependencies(self):
        component = self.repo / COMPONENT
        (component / "mode").write_text("one")
        (component / "kustomization.yaml").write_text(
            "kind: Component\nconfigMapGenerator: [{name: config, files: [key=mode]}]\n")
        parent = "templates/kustomize/worker/1.0.0"
        (self.repo / parent).mkdir(parents=True)
        (self.repo / parent / "kustomization.yaml").write_text(f"resources: [../../../../{BASE}]\n")
        self.rewrite_records()
        issued = self.commit()
        (component / "mode").write_text("two")
        self.rewrite_records()
        issues = self.rejected("published_dependency_changed", base=issued)
        self.assertEqual({i["id"] for i in issues}, {COMPONENT, BASE, parent})

    def test_chart_metadata_and_exact_local_subchart(self):
        parent = "templates/helm/http-binding/0.1.0"
        folder = self.repo / parent
        folder.mkdir(parents=True)
        app = self.repo / "apps/echo-api/prod/helm"
        for name in ("Chart.yaml", "Chart.lock"):
            shutil.copyfile(app / name, folder / name)
        self.rewrite_records()
        issued = self.commit()
        self.change(HELM + "/values.yaml", "replicas: 1", "replicas: 2")
        self.rewrite_records()
        problems = self.rejected("published_dependency_changed", base=issued)
        self.assertIn(parent, [i["id"] for i in problems])
        for name, old, new, error in [
                ("Chart.yaml", "file://", "https://", "nonlocal_chart"),
                ("Chart.yaml", "  version: 1.0.0", "  version: 1.x", "chart_version_mismatch"),
                ("Chart.lock", "version: 1.0.0", "version: 1.2.0", "chart_lock_mismatch"),
                ("Chart.yaml", "name: http-binding", "name: other", "chart_identity_mismatch")]:
            with self.subTest(error=error):
                self.change(parent + "/" + name, old, new)
                self.rejected(error)
                shutil.copyfile(app / name, folder / name)

    @unittest.skipUnless(shutil.which("helm") and shutil.which("kubectl"), "local rendering tools required")
    def test_sample_native_layouts_and_target_only_rollback(self):
        def render(*args):
            raw = subprocess.check_output(args, cwd=self.repo, text=True, stderr=subprocess.PIPE)
            docs = [d for d in yaml.safe_load_all(raw) if d]
            self.assertCountEqual([d["kind"] for d in docs], ["Deployment", "Service"])
            return next(d["spec"] for d in docs if d["kind"] == "Deployment")

        app = "apps/echo-api/prod"
        chart = app + "/helm"
        overlay = app + "/kustomize"
        subprocess.run(["helm", "dependency", "build", "--skip-refresh", chart], cwd=self.repo,
                       check=True, capture_output=True)
        wrapper = render("helm", "template", "fixture", chart, "-f", chart + "/app/values.yaml",
                         "-f", chart + "/env/values.yaml", "-f", chart + "/release.values.yaml")
        shared = render("helm", "template", "fixture", HELM, "--set", "appName=echo-api,replicas=5",
                        "--set", "image.repository=registry.example.invalid/example/echo-api",
                        "--set-string", "image.digest=sha256:" + "a" * 64)
        self.assertEqual(wrapper["replicas"], shared["replicas"])
        self.assertEqual(wrapper["template"]["spec"]["containers"][0]["image"],
                         shared["template"]["spec"]["containers"][0]["image"])
        shutil.rmtree(self.repo / chart / "charts")
        next_base = BASE.replace("1.0.0", "1.1.0")
        shutil.copytree(self.repo / BASE, self.repo / next_base)
        self.change(next_base + "/deployment.yaml", "minReadySeconds: 0", "minReadySeconds: 5")
        self.rewrite_records()
        self.assertEqual(self.compare()["status"], "review_required")
        published = self.commit()
        self.assertEqual(render("kubectl", "kustomize", overlay)["minReadySeconds"], 0)
        self.change(overlay + "/kustomization.yaml", BASE, next_base)
        self.change(overlay + "/env/20-replicas.yaml", "replicas: 5", "replicas: 6")
        self.assertEqual(render("kubectl", "kustomize", overlay)["minReadySeconds"], 5)
        self.assertEqual(self.compare(base=published)["status"], "unchanged")
        self.change(overlay + "/kustomization.yaml", next_base, BASE)
        restored = render("kubectl", "kustomize", overlay)
        self.assertEqual((restored["minReadySeconds"], restored["replicas"]), (0, 6))
        self.assertEqual(self.compare(base=published)["status"], "unchanged")
