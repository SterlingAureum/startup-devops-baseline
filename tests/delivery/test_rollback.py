"""Exercise dev rollback and recovery against real Git history, with no network."""
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts/delivery"))
import app_release
import common
import flow
import promotion_check
import rollback
from common import Rejected, git


class RollbackTests(unittest.TestCase):
    repo = "team/fork"
    demo = "demo-api"
    echo = "echo"
    old = "sha256:" + "1" * 64
    new = "sha256:" + "2" * 64

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name) / "work"
        self.root.mkdir()
        self.cfg = common.config()
        self.cfg["additional_apps"] = {self.echo: {
            "source_check": ["make", "test"], "deployments": {"aws-dev": "deploy"},
            "publish": {"environment": "aws-dev", "merge_policy": "auto"}}}
        self.addCleanup(patch.stopall)
        for module in (common, rollback, flow):
            patch.object(module, "ROOT", self.root).start()
        patch.object(promotion_check, "config", return_value=self.cfg).start()
        patch.dict(os.environ, GITHUB_REPOSITORY=self.repo, PR_REPOSITORY=self.repo).start()
        git("init", "-q", "-b", "main")
        git("config", "user.name", "Test")
        git("config", "user.email", "test@example.invalid")
        self.helm = app_release.release_target(self.cfg, self.demo)
        self.workload = app_release.release_target(self.cfg, self.echo)
        for path in [self.helm, self.workload]:
            (self.root / path).parent.mkdir(parents=True)
        self.initial = self.commit(self.workload, self.manifest(self.old, 1))
        self.first = self.commit(self.helm, self.values(self.old, "a", 1))
        self.commit(self.workload, self.manifest(self.new, 3))
        self.base = self.commit(self.helm, self.values(self.new, "b", 3))

    def commit(self, name, text):
        (self.root / name).write_text(text)
        git("add", "--", name)
        git("commit", "-qm", "update " + name)
        return git("rev-parse", "HEAD")

    def manifest(self, digest, replicas):
        return f"""kind: Deployment
metadata: {{name: echo}}
spec:
  replicas: {replicas}
  template:
    spec:
      containers:
        - name: echo
          image: ghcr.io/team/fork/echo@{digest} # keep
"""

    def values(self, digest, letter, replicas):
        tag = "sha-" + letter * 7
        return yaml.safe_dump({
            "image": {"repository": "ghcr.io/team/fork/demo-api", "digest": digest, "tag": tag},
            "release": {"applicationVersion": tag}, "replicaCount": replicas,
            "delivery": {"sourceRepository": self.repo, "sourceCommit": letter * 40,
                         "workflowRunId": str(replicas), "workflowRunAttempt": "1"},
        }, sort_keys=False)

    def plan(self, name, target="previous"):
        return rollback.plan(self.cfg, name, self.base, target, self.repo)

    def gate(self, proposal, head):
        with patch.object(sys, "argv", ["promotion_check", "--base", self.base, "--head", head,
                                        "--proposal-branch", proposal.branch]):
            return promotion_check.main()

    def register(self, central=False):
        self.descriptor = f"apps/{self.echo}/delivery.json"
        if central:
            self.descriptor = "delivery/standard/config.json"
            (self.root / self.descriptor).parent.mkdir(parents=True, exist_ok=True)
        self.base = self.commit(self.descriptor, self.registration())

    def registration(self):
        entry = self.cfg["additional_apps"][self.echo]
        return json.dumps(entry if self.descriptor.startswith("apps/") else self.cfg)

    def move(self, folder, filename="workload.yaml", *, copy=False, edit=False):
        entry = self.cfg["additional_apps"][self.echo]
        entry["deployments"]["aws-dev"] = folder
        entry["publish"]["manifest"] = filename
        new = app_release.release_target(self.cfg, self.echo)
        (self.root / new).parent.mkdir(parents=True, exist_ok=True)
        if copy:
            (self.root / new).write_bytes((self.root / self.workload).read_bytes())
        else:
            git("mv", self.workload, new)
        if edit:
            (self.root / new).write_text(self.manifest(self.new, 7))
        git("add", "--", new)
        self.workload = new
        self.base = self.commit(self.descriptor, self.registration())

    def test_move_merge_and_filename_change_keep_previous_and_pinned_rollback(self):
        self.register()
        original = self.workload
        stale = self.plan(self.echo)
        git("checkout", "-qb", "move")
        self.move("kustomize")
        side_commit = self.base
        git("checkout", "-q", "main")
        git("merge", "--no-ff", "-qm", "merge move", "move")
        self.base = git("rev-parse", "HEAD")
        self.assertEqual(self.plan(self.echo).current, self.base)
        with self.assertRaises(Rejected):
            self.plan(self.echo, side_commit)
        self.move("kustomize", "api.yaml")
        self.base = self.commit(self.workload, self.manifest(self.new, 8))
        plan = self.plan(self.echo)
        self.assertEqual(plan, self.plan(self.echo, self.initial[:10]))
        self.assertEqual(plan.historical_path, original)
        self.assertEqual(plan.path, self.workload)
        self.assertEqual(plan.content, self.manifest(self.old, 8))
        head = self.commit(plan.path, plan.content)
        self.assertEqual(self.gate(plan, head), 0)
        self.assertEqual(self.gate(stale, head), 1)

    def test_catalog_move_and_new_release_select_latest_distinct_digest(self):
        self.register(central=True)
        self.move("custom/deploy")
        move = self.base
        self.base = self.commit(self.workload, self.manifest("sha256:" + "3" * 64, 4))
        self.assertEqual(self.plan(self.echo).selected, move)
        self.assertEqual(self.plan(self.echo, self.initial).content, self.manifest(self.old, 4))

    def test_copy_does_not_inherit_old_releases(self):
        self.register()
        self.move("kustomize", copy=True)
        with self.assertRaisesRegex(Rejected, "No earlier"):
            self.plan(self.echo)

    def test_move_with_edits_does_not_inherit_old_releases(self):
        self.register()
        self.move("kustomize", edit=True)
        with self.assertRaisesRegex(Rejected, "No earlier"):
            self.plan(self.echo, self.initial)

    def test_recreated_path_starts_new_history(self):
        self.register()
        git("rm", self.workload)
        git("commit", "-qm", "retire")
        (self.root / self.workload).parent.mkdir(exist_ok=True)
        self.base = self.commit(self.workload, self.manifest(self.new, 4))
        with self.assertRaisesRegex(Rejected, "No earlier"):
            self.plan(self.echo)

    def test_move_from_unregistered_file_cannot_import_its_history(self):
        self.register()
        self.commit(self.descriptor, json.dumps({"deployments": {"aws-dev": "deploy"}}))
        self.move("kustomize")
        with self.assertRaisesRegex(Rejected, "No earlier"):
            self.plan(self.echo)

    def test_echo_restores_only_image_and_allows_unrelated_updates(self):
        plan = self.plan(self.echo)
        self.assertEqual(plan.selected, self.initial)
        self.assertEqual(plan.content, self.manifest(self.old, 3))
        self.base = self.commit("unrelated", "ok")
        head = self.commit(plan.path, plan.content)
        self.assertEqual(self.gate(plan, head), 0)
        route = flow.classify([plan.path], self.cfg, base=self.base)
        self.assertEqual(route["publish_apps"], [])
        self.assertEqual(route["additional_tasks"], [{"app": "echo", "environment": "aws-dev"}])
        self.assertFalse(route["application"])
        self.assertTrue(app_release.stale_build(self.cfg, self.echo, self.base, head))
        self.assertFalse(app_release.stale_build(self.cfg, self.echo, head, head))

    def test_standard_receipt_is_required_and_test_is_not_automatically_proposed(self):
        plan = self.plan(self.demo, self.first[:9])
        data = yaml.safe_load(plan.content)
        self.assertEqual(data["replicaCount"], 3)
        self.assertEqual(data["delivery"]["sourceCommit"], "a" * 40)
        head = self.commit(plan.path, plan.content)
        with patch.object(rollback, "require_published") as receipt:
            self.assertEqual(self.gate(plan, head), 0)
            receipt.assert_called_once_with(self.repo, data)
            receipt.side_effect = Rejected("expired")
            self.assertEqual(self.gate(plan, head), 1)
        route = flow.classify([plan.path], self.cfg, base=self.base)
        self.assertEqual(route["runtime_targets"], ["aws-dev"])
        self.assertFalse(route["propose_test"])
        self.assertFalse(route["application"])
        self.commit(plan.path, self.values("sha256:" + "3" * 64, "c", 3))
        self.assertTrue(flow.classify([plan.path], self.cfg, base=head)["propose_test"])

    def test_wrong_history_repo_and_target_are_rejected(self):
        for target in (self.base, self.initial, "main", "a" * 40):
            with self.subTest(target=target), self.assertRaises(Rejected):
                self.plan(self.demo, target)
        with self.assertRaises(Rejected):
            rollback.plan(self.cfg, self.echo, self.base, "previous", "other/fork")
        with self.assertRaises(Rejected):
            self.plan("missing")
        plan = self.plan(self.demo)
        head = self.commit(plan.path, plan.content)
        with patch.dict(os.environ, PR_REPOSITORY="other/fork"):
            self.assertEqual(self.gate(plan, head), 1)
        with self.assertRaises(Rejected):
            rollback.check_rollback(self.cfg, plan.branch.replace("aws-dev", "aws-test"), self.base, head)

    def test_config_edits_extra_paths_and_moving_release_are_rejected(self):
        plan = self.plan(self.echo)
        head = self.commit(plan.path, self.manifest(self.old, 7))
        self.assertEqual(self.gate(plan, head), 1)
        self.commit(plan.path, plan.content)
        other = self.commit("unrelated", "extra change")
        self.assertEqual(self.gate(plan, other), 1)
        self.base = self.commit(plan.path, self.manifest(self.new, 4))
        head = self.commit(plan.path, self.manifest(self.old, 4))
        self.assertEqual(self.gate(plan, head), 1)

    def test_retry_after_push_and_closed_pr_reuses_branch_and_never_merges(self):
        remote = str(self.root.parent / "remote.git")
        git("clone", "--bare", str(self.root), remote)
        git("remote", "add", "origin", remote)
        plan = self.plan(self.echo)
        (self.root / plan.path).write_text(plan.content)
        url = "https://example.invalid/pull/1"
        with patch.object(rollback, "gh", side_effect=["[]", OSError("interrupted")]), self.assertRaises(OSError):
            rollback.open_pr(plan, self.base, self.repo, "review")
        head = git("rev-parse", "HEAD")
        git("checkout", "--detach", self.base)
        pulls = json.dumps([{"html_url": url, "head": {"sha": head}}])
        with patch.object(rollback, "gh", side_effect=["[]", url, pulls]) as gh:
            for _ in range(2):
                self.assertEqual(rollback.open_pr(plan, self.base, self.repo, "review"), url)
            self.assertEqual([call.args[1] for call in gh.call_args_list if call.args[0] == "pr"], ["create"])
        self.assertEqual(git("ls-remote", "origin", "refs/heads/" + plan.branch).split()[0], head)

    def test_first_publication_has_no_earlier_release(self):
        with self.assertRaisesRegex(Rejected, "No earlier"):
            rollback.plan(self.cfg, self.echo, self.initial, "previous", self.repo)
