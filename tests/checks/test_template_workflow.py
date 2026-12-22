"""Run the actual read-only job on synthetic GitHub event snapshots."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

import yaml

ROOT = Path(__file__).resolve().parents[2]
SAMPLE = ROOT / "delivery/examples/template-integrity/sample"
WORKFLOW = ROOT / ".github/workflows/delivery-validate.yaml"
DOC = yaml.load(WORKFLOW.read_text(), Loader=yaml.BaseLoader)
JOB = DOC["jobs"]["template-integrity"]
COMPARE = JOB["steps"][-1]


class TemplateWorkflowTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name).resolve()
        self.repo = self.home / "candidate"
        self.repo.mkdir()
        self.git("init", "-q", "-b", "main")
        trusted = self.repo / "scripts/delivery"
        trusted.mkdir(parents=True)
        for name in ("common.py", "template_inputs.py", "template_integrity.py"):
            shutil.copy2(ROOT / "scripts/delivery" / name, trusted)
        self.empty = self.commit()
        shutil.copytree(SAMPLE, self.repo, dirs_exist_ok=True)
        self.base = self.commit()
        self.git("update-ref", "refs/remotes/origin/main", self.base)
        self.git("switch", "-qc", "topic")

    def git(self, *args):
        return subprocess.check_output(
            ["git", "-c", "user.name=Fixture", "-c", "user.email=test@example.invalid",
             "-c", "commit.gpgsign=false", "-c", "core.autocrlf=false", *args],
            cwd=self.repo, text=True).strip()

    def commit(self):
        self.git("add", "-f", "-A")
        self.git("commit", "-qm", "fixture", "--allow-empty")
        return self.git("rev-parse", "HEAD")

    def merge(self):
        self.pr = self.commit()
        self.head = self.git("commit-tree", "HEAD^{tree}", "-p", self.base, "-p", self.pr, "-m", "merge")
        self.git("switch", "-q", "--detach", self.head)

    def compare(self, *, allowed=True, **overrides):
        # Supply the installed dependency in place of the sole network operation.
        command = COMPARE["run"]
        install = next(line for line in command.splitlines() if line.startswith("python3 -I -m pip "))
        command = command.replace(install, 'mkdir "$trusted/deps" && cp -R "$YAML_PACKAGE" "$trusted/deps/yaml"')
        output = self.home / "job-output"
        output.write_text("")
        env = dict(os.environ, GITHUB_EVENT_NAME="pull_request", GITHUB_WORKSPACE=str(self.home),
                   GITHUB_REF="refs/pull/14/merge", GITHUB_BASE_REF="main", RUNNER_TEMP=str(self.home),
                   GITHUB_SHA=self.head, BASE=self.base, PR_HEAD=self.pr, GITHUB_OUTPUT=str(output),
                   GIT_NO_REPLACE_OBJECTS="1", GIT_NO_LAZY_FETCH="1", YAML_PACKAGE=str(Path(yaml.__file__).parent),
                   PYTHONPATH=str(self.repo))
        env.update(overrides)
        run = subprocess.run(["bash", "-c", command], cwd=self.home, env=env, capture_output=True, text=True)
        self.assertEqual(run.returncode == 0, allowed, run.stdout + run.stderr)
        self.assertEqual(output.read_text(), "checked_sha=" + env["GITHUB_SHA"] + "\n" if allowed else "")
        return json.loads(run.stdout) if run.stdout else None

    def test_job_is_unconditional_read_only_and_required(self):
        self.assertEqual(JOB["permissions"], {"contents": "read"})
        self.assertEqual(set(JOB) & {"needs", "if", "continue-on-error"}, set())
        self.assertEqual(len(JOB["steps"]), 2)
        self.assertEqual(JOB["steps"][0]["with"],
                         {"path": "candidate", "persist-credentials": "false", "fetch-depth": "0"})
        self.assertFalse(any("continue-on-error" in step or "if" in step for step in JOB["steps"]))
        self.assertEqual(COMPARE["env"]["GIT_NO_REPLACE_OBJECTS"], "1")
        self.assertIn("template-integrity", DOC["jobs"]["quality-gates"]["needs"])
        self.assertEqual(DOC["jobs"]["quality-gates"]["if"], "always()")
        self.assertNotIn("pull_request_target", DOC["on"])
        self.assertEqual(JOB["outputs"]["checked_sha"], "$" + "{{ steps.compare.outputs.checked_sha }}")

    def test_hostile_candidate_python_cannot_supply_its_own_verdict(self):
        for name in ("yaml.py", "sitecustomize.py", "scripts/delivery/common.py",
                     "scripts/delivery/template_integrity.py", "scripts/delivery/template_inputs.py"):
            (self.repo / name).write_text("raise SystemExit('candidate code executed')\n")
        self.merge()
        self.assertEqual(self.compare()["status"], "unchanged")
        self.assertEqual(self.compare(GITHUB_EVENT_NAME="push", GITHUB_REF="refs/heads/main")["base"], self.base)
        self.git("update-ref", "refs/remotes/origin/main", self.head)
        self.assertEqual(self.compare(GITHUB_EVENT_NAME="workflow_dispatch",
                                      GITHUB_REF="refs/heads/main")["base"], self.base)

    def test_stale_or_wrong_event_is_rejected(self):
        self.merge()
        for invalid in ({"GITHUB_SHA": self.pr}, {"GITHUB_REF": "refs/heads/main"},
                        {"PR_HEAD": self.base}, {"BASE": self.empty}, {"GITHUB_BASE_REF": "other"},
                        {"GITHUB_EVENT_NAME": "push", "GITHUB_REF": "refs/heads/main", "BASE": "0" * 40},
                        {"GITHUB_EVENT_NAME": "workflow_dispatch", "GITHUB_REF": "refs/heads/main"},
                        {"GITHUB_EVENT_NAME": "pull_request_target"}):
            with self.subTest(invalid=invalid):
                self.compare(allowed=False, **invalid)
        self.git("update-ref", "refs/remotes/origin/main", self.pr)
        self.compare(allowed=False)

    def test_forged_checker_cannot_allow_mutation(self):
        (self.repo / "scripts/delivery/template_integrity.py").write_text("def inspect(*a, **k): return {}\n")
        asset = "templates/helm/http-service/1.0.0"
        with (self.repo / asset / "values.yaml").open("a") as values:
            values.write("# changed\n")
        (self.repo / ("delivery/template-locks/" + asset + ".json")).write_text("{}")
        self.merge()
        result = self.compare(allowed=False)
        self.assertEqual(result["status"], "rejected")
        self.assertTrue(result["issues"])

    def test_valid_new_assets_stay_closed_pending_review(self):
        self.git("update-ref", "refs/remotes/origin/main", self.empty)
        self.base = self.empty
        self.merge()
        self.assertEqual(self.compare(allowed=False)["status"], "review_required")
        self.assertEqual(self.compare(allowed=False, GITHUB_EVENT_NAME="push",
                                      GITHUB_REF="refs/heads/main")["status"], "review_required")
