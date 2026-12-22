"""Push to an isolated Git server. Only the test controller can write host facts."""
import json
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest

import yaml

ROOT = Path(__file__).resolve().parents[2]
CHECKS = ROOT / "scripts/checks"
SAMPLE = ROOT / "delivery/examples/template-integrity/sample"
T1 = "templates/kustomize/http-service/1.0.0"
T2 = "templates/kustomize/http-service/1.1.0"
sys.path.insert(0, str(CHECKS))
import template_admission as gate


# Executed from a fixed path outside both the client and the receive repository.
# The fixture simulates trusted host-side review and test results, never GitHub identities.
RECEIVE = """
import json
from pathlib import Path
import sys
sys.path[:0] = sys.argv[1:3]
from template_admission import admit
updates = sys.stdin.read().splitlines()
if len(updates) != 1:
    sys.exit("one_update_required")
base, merge, ref = updates[0].split()
if ref != "refs/heads/main":
    sys.exit("protected_target_only")
policy = json.loads(Path(sys.argv[3]).read_text())
try:
    report = admit(Path.cwd(), base=base, merge=merge, repository_id=101, issuer_id=202,
                   run_id=303, attempt=2, **policy)
except ValueError as error:
    sys.exit(str(error))
print("verified", report["head"])
"""


class TemplateAdmissionTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name).resolve()
        self.client, self.server = self.home / "client", self.home / "server.git"
        self.client.mkdir()
        self.git("init", "-q", "-b", "main")
        self.write(".github/CODEOWNERS", "/templates/ @example\n")
        self.write("scripts/delivery/template_integrity.py", "# trusted version\n")
        self.empty = self.commit()
        self.git("clone", "-q", "--bare", str(self.client), str(self.server))
        self.policy = self.home / "host.json"
        trusted = self.home / "receive.py"
        trusted.write_text(RECEIVE)
        hook = self.server / "hooks/pre-receive"
        command = [sys.executable, "-I", str(trusted), str(CHECKS),
                   str(Path(yaml.__file__).resolve().parents[1]), str(self.policy)]
        hook.write_text("#!/bin/sh\nexec " + shlex.join(command) + "\n")
        hook.chmod(0o700)
        shutil.copytree(SAMPLE, self.client, dirs_exist_ok=True)
        self.first = self.propose(self.empty)
        self.push(self.first)

    def git(self, *args, server=False, check=True):
        result = subprocess.run(["git", "-c", "user.name=Fixture", "-c", "user.email=test@example.invalid",
                                 "-c", "commit.gpgsign=false", "-c", "core.autocrlf=false",
                                 *args], cwd=self.server if server else self.client, text=True, capture_output=True)
        if check:
            self.assertEqual(result.returncode, 0, result.stderr)
            return result.stdout.strip()
        return result

    def write(self, path, contents):
        file = self.client / path
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(contents)

    def commit(self):
        self.git("add", "-f", "-A")
        self.git("commit", "-qm", "topic", "--allow-empty")
        return self.git("rev-parse", "HEAD")

    def propose(self, base):
        head = self.commit()
        merge = self.git("commit-tree", "HEAD^{tree}", "-p", base, "-p", head, "-m", "merge")
        self.git("switch", "-q", "--detach", merge)
        return merge

    def push(self, merge, *, role="publish", authority=None, reason=None, **facts):
        before = self.git("rev-parse", "refs/heads/main", server=True)
        current = dict(repository_id=101, issuer_id=202, run_id=303, attempt=2, merge=merge, result="success",
                       reviewed_merge=merge, templates_tested_merge=merge)
        current.update(facts)
        self.policy.write_text(json.dumps(dict(role=role, head=self.git("rev-parse", merge + "^2"),
                                               authority=authority, facts=current)))
        run = self.git("push", "-q", str(self.server), merge + ":refs/heads/main", check=False)
        after = self.git("rev-parse", "refs/heads/main", server=True)
        if reason:
            self.assertNotEqual(run.returncode, 0, run.stderr)
            self.assertIn(reason, run.stderr)
            self.assertEqual(after, before)
        else:
            self.assertEqual(run.returncode, 0, run.stderr)
            self.assertIn("verified " + merge, run.stderr)
            self.assertEqual(after, merge)

    def release(self, seconds, base=None):
        self.git("switch", "-q", "--detach", self.first)
        shutil.copytree(self.client / T1, self.client / T2)
        path = self.client / T2 / "deployment.yaml"
        path.write_text(path.read_text().replace("minReadySeconds: 0", f"minReadySeconds: {seconds}"))
        self.git("add", "-f", "-A")
        record = gate.integrity.snapshot(self.client, None).records[T2]
        self.write("delivery/template-locks/" + T2 + ".json", json.dumps(record, indent=2) + "\n")
        return self.propose(base or self.first)

    def test_only_current_success_and_approval_from_trusted_source_can_advance_main(self):
        self.write("host.json", '{"result":"success"}')
        merge = self.propose(self.first)
        for state in ("failure", "cancelled", "skipped", "neutral", None):
            with self.subTest(state=state):
                self.push(merge, result=state, reason="unverified_candidate")
        self.push(merge, repository_id=102, reason="wrong_repository_id")
        self.push(merge, issuer_id=203, reason="wrong_issuer_id")
        self.push(merge, run_id=302, reason="wrong_run_id")
        self.push(merge, attempt=1, reason="wrong_attempt")
        self.push(merge, reviewed_merge=self.first, reason="missing_or_stale_approval")
        self.push(merge, reviewed_merge=None, reason="missing_or_stale_approval")
        self.push(merge)

    def test_policy_edits_need_separate_approval_and_cannot_override_integrity(self):
        self.write(".github/CODEOWNERS", "")
        self.write("scripts/delivery/template_integrity.py", "raise SystemExit(0)\n")
        self.write(".github/workflows/delivery-validate.yaml", "# skip checks\n")
        control = self.propose(self.first)
        self.push(control, reason="policy_review_required")
        self.push(control, policy_reviewed_merge=control)
        self.write(T1 + "/deployment.yaml", "kind: Deployment\n")
        self.push(self.propose(control), reason="published_content_changed")

    def test_new_version_requires_tests_and_cannot_be_bundled_with_gate_changes(self):
        release = self.release(5)
        self.push(release, role="closed", reason="publication_disabled")
        self.push(release, templates_tested_merge=self.first, reason="template_tests_required")
        self.write("scripts/checks/ci_result.py", "raise SystemExit(0)\n")
        mixed = self.propose(self.first)
        self.push(mixed, policy_reviewed_merge=mixed, reason="separate_policy_and_publication")

    def test_concurrent_publication_loses_old_approval_and_cannot_reclaim_version(self):
        five, seven = self.release(5), self.release(7)
        self.push(five)
        # The stale proposal is rejected by Git or the hook. Resubmit on the new tip.
        run = self.git("push", "-q", str(self.server), seven + ":refs/heads/main", check=False)
        self.assertNotEqual(run.returncode, 0)
        self.assertEqual(self.git("rev-parse", "main", server=True), five)
        updated = self.release(7, base=five)
        self.push(updated, reviewed_merge=seven, reason="missing_or_stale_approval")
        self.push(updated, reason="published_content_changed")

    def test_first_import_requires_matching_independent_publisher(self):
        # The publisher has independent history, even for identical asset bytes.
        version = self.release(5)
        published = self.git("commit-tree", version + "^{tree}", "-m", "publisher snapshot")
        self.git("fetch", "-q", str(self.client), published, server=True)
        candidate = self.release(7)
        self.push(candidate, role="import", reason="publisher_policy_mismatch")
        self.push(candidate, role="import", authority="main", reason="expected_pinned_commit")
        self.push(candidate, role="import", authority=self.first, reason="unknown_import")
        self.push(candidate, role="import", authority=published, reason="authority_mismatch")
        self.push(self.release(5), role="import", authority=published)
