"""Race and retry checks using a local remote and a stand-in for the GitHub PR API."""
import argparse
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts/delivery"))
import app_release
import common
import flow
import promotion_check
from common import git


class ReleaseConcurrencyTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name) / "work"
        self.root.mkdir()
        self.cfg = common.config()
        self.cfg["additional_apps"] = {}
        self.cfg["application"]["merge_policy"] = "manual"
        self.catalog = self.root / "delivery/standard/config.json"
        self.catalog.parent.mkdir(parents=True)
        self.catalog.write_text(json.dumps(self.cfg))
        target = app_release.release_target(self.cfg, "demo-api")
        (self.root / target).parent.mkdir(parents=True)
        (self.root / target).write_bytes(common.repo_path(target).read_bytes())
        self.entry = {"deployments": {"aws-dev": "deploy"}, "publish": {"environment": "aws-dev"},
                      "source_check": ["python3", "test.py"]}
        self.cfg["additional_apps"]["echo"] = self.entry
        self.manifest = self.root / app_release.release_target(self.cfg, "echo")
        self.manifest.parent.mkdir(parents=True)
        self.manifest.write_text("""kind: Deployment
metadata: {name: echo}
spec:
  template:
    spec:
      containers:
        - name: echo
          image: seed/echo@sha256:""" + "f" * 64 + "\n")
        self.descriptor = self.root / "apps/echo/delivery.json"
        self.descriptor.write_text(json.dumps(self.entry))
        self.pulls = {}
        self.addCleanup(patch.stopall)
        for module in (common, flow, app_release):
            patch.object(module, "ROOT", self.root).start()
        for module in (flow, app_release, promotion_check):
            patch.object(module, "config", return_value=self.cfg).start()
        patch.dict(os.environ, GITHUB_REF="refs/heads/main", GITHUB_REPOSITORY="team/fork",
                   GITHUB_RUN_ATTEMPT="1", PUBLISH_ATTEMPT="1", DELIVERY_PR_TOKEN="test-only").start()
        patch.object(flow, "render_environment").start()
        patch.object(app_release, "summary").start()
        patch.object(flow, "summary").start()
        self.github = patch.object(app_release, "gh", side_effect=self.api).start()
        patch.object(app_release, "rendered", side_effect=lambda folder: [common.load_yaml(self.manifest)]).start()
        patch.object(app_release.additional_apps, "check_deployments").start()
        limits = self.root / app_release.additional_apps.LIMIT_RANGE
        limits.parent.mkdir(parents=True)
        limits.write_text("{}")
        git("init", "-b", "main")
        git("config", "user.email", "test@example.invalid")
        git("config", "user.name", "Test")
        git("init", "--bare", str(self.root.parent / "remote.git"))
        git("remote", "add", "origin", str(self.root.parent / "remote.git"))
        git("add", ".")
        git("commit", "-m", "initial")
        self.first = self.advance("apps/echo/src", "v3")

    def advance(self, path, contents):
        git("checkout", "main")
        (self.root / path).write_text(contents)
        git("add", ".")
        git("commit", "-m", "update " + path)
        git("push", "origin", "main")
        return git("rev-parse", "main")

    def api(self, *args):
        if args[:2] == ("pr", "create"):
            branch = args[args.index("--head") + 1]
            self.assertNotIn(branch, self.pulls)
            number = len(self.pulls) + 1
            url = f"https://example.invalid/pull/{number}"
            self.pulls[branch] = {"number": number, "html_url": url}
            return url
        if args[:3] == ("api", "--method", "GET"):
            branch = args[-1].split(":")[1]
            if branch not in self.pulls:
                return "[]"
            head = {"sha": git("rev-parse", "origin/" + branch), "repo": {"full_name": "team/fork"}}
            return json.dumps([dict(self.pulls[branch], head=head)])
        if args[:3] == ("api", "--method", "PATCH"):
            return "{}"
        self.fail(f"Unexpected gh command: {args}")

    def publish(self, source, number, app="echo"):
        git("checkout", "--detach", source)
        digest = "sha256:" + str(number) * 64
        with patch.dict(os.environ, GITHUB_RUN_ID=str(number), GITHUB_RUN_NUMBER=str(number)):
            if app == "echo":
                app_release.propose(app, digest)
            else:
                args = argparse.Namespace(target="aws-dev", candidate=None, commit=source,
                                          image=f"ghcr.io/team/fork/{app}@{digest}")
                flow.create_pr(args, self.cfg)
        return git("rev-parse", f"origin/delivery/apps/{app}/aws-dev")

    def test_latest_wins_even_after_revert_and_late_retry(self):
        first = self.publish(self.first, 3)
        latest = self.advance("apps/echo/src", "v4")
        head = self.publish(latest, 4)
        self.assertNotEqual(first, head)
        self.assertEqual(self.publish(latest, 4), head)
        self.github.reset_mock()
        self.assertEqual(self.publish(self.first, 5), head)
        self.advance("apps/echo/src", "v3")
        self.assertEqual(self.publish(self.first, 6), head)
        self.github.assert_not_called()
        self.assertEqual(len(self.pulls), 1)

    def test_apps_are_independent_and_standard_pr_is_reused(self):
        head = self.publish(self.first, 3, "demo-api")
        echo = self.publish(self.first, 3)
        self.assertEqual(len(self.pulls), 2)
        latest = self.advance("apps/demo-api/Dockerfile", "FROM scratch")
        updated = self.publish(latest, 4, "demo-api")
        self.assertNotEqual(head, updated)
        self.assertEqual(self.publish(self.first, 5, "demo-api"), updated)
        self.assertEqual(git("rev-parse", "origin/delivery/apps/echo/aws-dev"), echo)
        self.assertFalse(app_release.stale_build(self.cfg, "echo", self.first, latest))
        self.assertEqual(len(self.pulls), 2)

    def test_same_source_build_order_and_manual_edits(self):
        head = self.publish(self.first, 4)
        self.assertEqual(self.publish(self.first, 3), head)
        git("checkout", "--detach", head)
        self.manifest.write_text(self.manifest.read_text() + "# manual\n")
        git("commit", "-am", "manual")
        git("push", "origin", "HEAD:refs/heads/delivery/apps/echo/aws-dev")
        with self.assertRaisesRegex(common.Rejected, "unexpected commits"):
            self.publish(self.first, 5)

    def test_pr_rechecks_after_update_branch(self):
        head = self.publish(self.first, 3)
        branch = "delivery/apps/echo/aws-dev"
        for path, expected in (("unrelated", 0), ("apps/echo/src", 1)):
            base = self.advance(path, "new")
            git("checkout", "--detach", head)
            git("merge", "--no-edit", base)
            head = git("rev-parse", "HEAD")
            args = ["promotion_check", "--base", base, "--head", head, "--proposal-branch", branch]
            with patch.object(sys, "argv", args):
                self.assertEqual(promotion_check.main(), expected)

    def test_standard_merge_preview_checks_receipt_and_stale_source(self):
        head = self.publish(self.first, 3, "demo-api")
        branch = "delivery/apps/demo-api/aws-dev"
        for path, expected in (("unrelated", 0), ("apps/demo-api/Dockerfile", 1)):
            base = self.advance(path, "new")
            git("checkout", "--detach", base)
            git("merge", "--no-ff", "--no-edit", head)
            args = ["promotion_check", "--base", base, "--head", git("rev-parse", "HEAD"),
                    "--proposal-branch", branch]
            with patch.object(sys, "argv", args), patch.object(promotion_check, "require_published") as receipt:
                self.assertEqual(promotion_check.main(), expected)
                receipt.assert_called_once()

    def test_pr_creation_retry_reuses_pushed_branch(self):
        def fail_once(*args):
            if args[:2] == ("pr", "create"):
                raise OSError("interrupted")
            return self.api(*args)

        with patch.object(app_release, "gh", side_effect=fail_once), self.assertRaises(OSError):
            self.publish(self.first, 3)
        pushed = git("rev-parse", "origin/delivery/apps/echo/aws-dev")
        self.assertEqual(self.publish(self.first, 3), pushed)
        self.assertEqual(len(self.pulls), 1)

    def test_closed_digest_pr_retries_with_original_image_attempt(self):
        for app in ("echo", "demo-api"):
            head = self.publish(self.first, 3, app)
            branch = f"delivery/apps/{app}/aws-dev"
            del self.pulls[branch]
            with patch.dict(os.environ, GITHUB_RUN_ATTEMPT="2", PUBLISH_ATTEMPT="1"):
                self.assertEqual(self.publish(self.first, 3, app), head)
            self.assertIn(branch, self.pulls)

    def test_merged_update_branch_allows_next_release(self):
        head = self.publish(self.first, 3)
        base = self.advance("unrelated", "new")
        branch = "delivery/apps/echo/aws-dev"
        git("checkout", "--detach", head)
        git("config", "user.email", "maintainer@example.invalid")
        git("merge", "--no-edit", base)
        git("push", "origin", "HEAD:refs/heads/" + branch)
        updated = git("rev-parse", "HEAD")
        git("checkout", "main")
        git("merge", "--ff-only", updated)
        self.pulls.clear()
        latest = self.advance("apps/echo/src", "v4")
        self.assertNotEqual(self.publish(latest, 4), updated)
        self.assertIn(branch, self.pulls)

    def test_main_advances_before_push(self):
        def race(*args):
            if args[:3] == ("api", "--method", "GET"):
                git("push", "origin", "main")
            return self.api(*args)

        git("commit", "--allow-empty", "-m", "unrelated")
        with patch.object(app_release, "gh", side_effect=race), self.assertRaisesRegex(common.Rejected, "main changed"):
            self.publish(self.first, 3)
        self.assertFalse(self.pulls)
        self.assertFalse(git("ls-remote", "origin", "refs/heads/delivery/apps/*"))

    def test_policy_change_and_other_catalog_edits_do_not_discard_build(self):
        self.entry["required_profiles"] = ["clusters/aws/profiles/dev-alb-http"]
        self.advance("apps/echo/delivery.json", json.dumps(self.entry))
        catalog = json.loads(self.catalog.read_text())
        catalog["application"]["merge_policy"] = "auto"
        base = self.advance("delivery/standard/config.json", json.dumps(catalog))
        self.assertFalse(app_release.stale_build(self.cfg, "echo", self.first, base))
        self.entry["source_check"] = ["make", "test"]
        base = self.advance("apps/echo/delivery.json", json.dumps(self.entry))
        self.assertTrue(app_release.stale_build(self.cfg, "echo", self.first, base))
