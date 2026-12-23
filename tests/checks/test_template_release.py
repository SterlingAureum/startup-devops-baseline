"""Exercise both technical admission paths on real Git trees, with no host writes."""
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
SAMPLE = ROOT / "delivery/examples/template-integrity/sample"
ID = "templates/kustomize/http-service/1.0.0"
IDS = frozenset((ID, "components/kustomize/echo-format/1.0.0", "templates/helm/http-service/1.0.0"))
sys.path.insert(0, str(ROOT / "scripts/checks"))
from template_release import check_release, integrity


class ReleaseBatchTests(unittest.TestCase):
    def git(self, *args):
        return subprocess.check_output(["git", "-C", str(self.repo), "-c", "user.name=Test",
                                        "-c", "user.email=test@example.invalid", "-c", "commit.gpgsign=false",
                                        "-c", "core.autocrlf=false", *args], text=True).strip()

    def revision(self, *parents):
        self.git("add", "-f", "-A")
        return self.git("commit-tree", self.git("write-tree"),
                        *(arg for rev in parents for arg in ("-p", rev)), "-m", "fixture")

    def propose(self):
        self.topic = self.revision(self.base)
        self.head = self.revision(self.base, self.topic)

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.repo = Path(temp.name)
        self.git("init", "-q", "-b", "main")
        self.base = self.revision()
        for name in ("templates", "components", "delivery"):
            shutil.copytree(SAMPLE / name, self.repo / name)
        self.source = self.revision()
        self.propose()
        self.calls = []

    def record_test(self, role, ref, batch):
        self.calls.append((role, ref, batch))
        return True

    def check(self, **overrides):
        options = dict(base=self.base, topic=self.topic, head=self.head,
                       policy={IDS: ("import", self.source)}, test=self.record_test)
        return check_release(self.repo, **dict(options, **overrides))

    def test_matching_batch_is_eligible_for_host_review_and_rechecked_on_push(self):
        for role in ("publish", "import"):
            report = self.check(policy={IDS: (role, self.source)})
            self.assertEqual(report["status"], "review_required")
            self.assertEqual(report["release"], {"role": role, "tested": True, "tree": self.git("write-tree")})
            self.assertEqual(self.calls[-1], (role, self.source, IDS))
            final = self.git("commit-tree", self.git("write-tree"), "-p", self.base, "-p", self.topic, "-m", "final")
            self.assertNotEqual(final, self.head)
            self.assertEqual(self.check(head=final, policy={IDS: (role, self.source)})["head"], final)
        self.assertEqual(len(self.calls), 4)

    def test_missing_policy_unknown_batch_role_and_unpinned_source_are_closed(self):
        for policy, reason in ((None, "publication_closed"), ({}, "unapproved_batch"),
                               ({IDS: ("unknown", self.source)}, "unknown_role"),
                               ({IDS: ("import", "main")}, "expected_fixed_commit"),
                               ({IDS: ("import", self.base)}, "unknown_import")):
            with self.subTest(reason=reason), self.assertRaisesRegex(ValueError, reason):
                self.check(policy=policy)
        self.assertFalse(self.calls)

    def test_render_must_run_and_return_explicit_success(self):
        for test in (None, lambda *args: None, lambda *args: False, lambda *args: 1):
            with self.assertRaisesRegex(ValueError, "template_tests_required"):
                self.check(test=test)

    def test_self_consistent_rewrite_cannot_become_a_new_import(self):
        change = self.repo / ID / "deployment.yaml"
        change.write_text(change.read_text().replace("minReadySeconds: 0", "minReadySeconds: 7"))
        self.git("add", "-f", "-A")
        new = integrity.snapshot(self.repo, None).records[ID]
        (self.repo / ("delivery/template-locks/" + ID + ".json")).write_text(json.dumps(new, indent=2) + "\n")
        self.propose()
        self.assertEqual(integrity.inspect(self.repo, "scan", head=self.head)["status"], "consistent")
        with self.assertRaisesRegex(ValueError, "authority_mismatch"):
            self.check()
        self.base = self.source
        self.propose()
        with self.assertRaisesRegex(ValueError, "published_content_changed"):
            self.check()
        self.assertFalse(self.calls)

    def test_stale_parents_merge_edits_and_mixed_changes_block_testing(self):
        with self.assertRaisesRegex(ValueError, "wrong_merge_parents"):
            self.check(topic=self.source)
        (self.repo / "README.md").write_text("unrelated")
        self.head = self.revision(self.base, self.topic)
        with self.assertRaisesRegex(ValueError, "merge_tree_changed"):
            self.check()
        self.propose()
        with self.assertRaisesRegex(ValueError, "release_only"):
            self.check()
        self.assertFalse(self.calls)

    def test_no_release_needs_no_policy_or_rendering(self):
        self.base = self.source
        (self.repo / "README.md").write_text("ordinary change")
        self.propose()
        self.assertEqual(self.check(policy=None, test=None)["status"], "unchanged")
        self.assertFalse(self.calls)
