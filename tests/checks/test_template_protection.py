"""Offline ruleset profile and repository review coverage."""
from copy import deepcopy
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts/checks"))
import template_protection as protection


class TemplateProtectionTests(unittest.TestCase):
    def test_governance_changes_review_requirements_only(self):
        team = protection.profile()
        self.assertEqual(team, protection.profile(governance="team"))
        for mode, count in (("solo", 0), ("team", 1), ("enterprise", 2)):
            with self.subTest(mode=mode):
                proposed = protection.profile(governance=mode)
                review = proposed["rules"][2]["parameters"]
                self.assertEqual(review["required_approving_review_count"], count)
                for key in ("require_last_push_approval", "dismiss_stale_reviews_on_push", "require_code_owner_review"):
                    self.assertIs(review[key], count > 0)
                self.assertEqual(review["allowed_merge_methods"], ["merge"])
                self.assertTrue(review["required_review_thread_resolution"])
                self.assertEqual(proposed["enforcement"], "disabled")
                self.assertEqual(proposed["bypass_actors"], [])
                self.assertEqual(proposed["conditions"], team["conditions"])
                self.assertEqual(proposed["rules"][:2], team["rules"][:2])
                self.assertEqual(proposed["rules"][-1], team["rules"][-1])
                active = dict(proposed, enforcement="active")
                for target in protection.APPROVALS:
                    issues = protection.audit(active, protection.profile(governance=target))
                    self.assertEqual(bool(issues), target != mode)
        for invalid in ("", "auto", "personal", "Team", None):
            with self.assertRaises(ValueError):
                protection.profile(governance=invalid)

    def test_solo_rejects_extra_reviewers_and_hidden_bypass(self):
        expected = protection.profile(governance="solo")
        observed = dict(deepcopy(expected), enforcement="active")
        parameters = observed["rules"][2]["parameters"]
        parameters["required_reviewers"] = []
        self.assertEqual(protection.audit(observed, expected), [])
        for reviewers in ([{"minimum_approvals": 1}], None, False):
            parameters["required_reviewers"] = reviewers
            self.assertIn("pull_request.required_reviewers", protection.audit(observed, expected))
        parameters["required_reviewers"] = []
        parameters["required_approving_review_count"] = False
        self.assertIn("pull_request.required_approving_review_count", protection.audit(observed, expected))
        for mode in ("always", "pull_requests_only", None):
            changed = dict(observed, current_user_can_bypass=mode)
            self.assertIn("current_user_can_bypass", protection.audit(changed, expected))

    def test_higher_profile_needs_a_new_active_export_and_preserves_check_sources(self):
        for source, target in (("solo", "team"), ("team", "enterprise")):
            active = dict(protection.profile(202, governance=source), enforcement="active")
            proposed = protection.profile(202, governance=target)
            self.assertTrue(protection.audit(active, proposed))
            self.assertTrue(protection.audit(proposed, proposed))
            upgraded = deepcopy(active)
            upgraded["rules"][2] = deepcopy(proposed["rules"][2])
            self.assertEqual(protection.audit(upgraded, proposed), [])
            self.assertEqual(active["rules"][-1], upgraded["rules"][-1])
            self.assertTrue(protection.audit(upgraded, protection.profile(governance=target)))
            checks = upgraded["rules"][-1]["parameters"]["required_status_checks"]
            for item in checks:
                original = item.pop("integration_id")
                self.assertIn(item["context"], protection.audit(upgraded, proposed))
                item["integration_id"] = original

    def test_operator_selects_profile_and_repository_on_the_command_line(self):
        command = [sys.executable, str(ROOT / "scripts/checks/template_protection.py")]
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "export.json"
            for mode in ("solo", "team", "enterprise"):
                args = [*command, "--profile", mode]
                item = json.loads(subprocess.check_output(args))
                self.assertEqual(item, protection.profile(governance=mode))
                item.update(enforcement="active", source_type="Repository", source="example/lab")
                path.write_text(json.dumps(item))
                audit = [*args, "--audit", str(path), "--repository"]
                subprocess.run([*audit, "example/lab"], check=True, capture_output=True)
                for origin in ("example/other", "other/lab", "lab", ""):
                    result = subprocess.run([*audit, origin], capture_output=True)
                    self.assertNotEqual(result.returncode, 0)
                    self.assertFalse(result.stdout)
                del item["source_type"]
                path.write_text(json.dumps(item))
                self.assertEqual(subprocess.run([*audit, "example/lab"], capture_output=True).returncode, 1)
        for extra in (["--profile", "auto"], ["--repository", "example/lab"]):
            result = subprocess.run(command + extra, capture_output=True)
            self.assertEqual(result.returncode, 2)
            self.assertFalse(result.stdout)

    def test_standard_requires_both_actions_checks_and_owner_review(self):
        expected = protection.profile()
        self.assertEqual(expected["enforcement"], "disabled")
        self.assertEqual(expected["bypass_actors"], [])
        rules = {rule["type"]: rule.get("parameters") for rule in expected["rules"]}
        self.assertTrue(rules["pull_request"]["require_code_owner_review"])
        self.assertTrue(rules["pull_request"]["require_last_push_approval"])
        self.assertTrue(rules["required_status_checks"]["strict_required_status_checks_policy"])
        checks = rules["required_status_checks"]["required_status_checks"]
        self.assertEqual(checks, [{"context": name, "integration_id": 15368}
                                  for name in ("delivery quality-gates", "delivery template-integrity")])
        actual = deepcopy(expected)
        actual["enforcement"] = "active"
        self.assertEqual(protection.audit(actual, expected), [])
        self.assertEqual(protection.audit(actual, protection.profile(202)), [protection.ADMISSION])
        observed = actual["rules"][-1]["parameters"]["required_status_checks"]
        for i, check in enumerate(checks):
            for replacement in ([], [check, check], [{"context": check["context"]}],
                                [dict(check, integration_id=202)], [dict(check, integration_id="15368")]):
                with self.subTest(context=check["context"], replacement=replacement):
                    observed[:] = [checks[1 - i], *replacement]
                    self.assertIn(check["context"], protection.audit(actual, expected))
        observed[:] = [*checks, {"context": "other team check", "integration_id": 42}]
        self.assertEqual(protection.audit(actual, expected), [])

    def test_cli_defaults_to_standard_and_validates_opt_in_on_audit(self):
        command = [sys.executable, str(ROOT / "scripts/checks/template_protection.py")]
        with tempfile.TemporaryDirectory() as directory:
            export = Path(directory) / "rules.json"
            for option, expected, wrong in (([], protection.profile(), ["--app-id", "202"]),
                                            (["--app-id", "202"], protection.profile(202), [])):
                payload = json.loads(subprocess.check_output(command + option))
                self.assertEqual(payload, expected)
                export.write_text(json.dumps(dict(payload, enforcement="active")))
                audit = [*command, "--audit", str(export)]
                subprocess.run(audit + option, capture_output=True, check=True)
                mismatch = subprocess.run(audit + wrong, capture_output=True, text=True)
                self.assertEqual(mismatch.returncode, 1)
                self.assertIn(protection.ADMISSION, mismatch.stderr)
        for value in ("15368", "0", "", "unknown"):
            invalid = subprocess.run([*command, "--app-id", value], capture_output=True)
            self.assertEqual(invalid.returncode, 2)
            self.assertFalse(invalid.stdout)

    def test_never_generate_an_active_profile_or_reuse_actions_as_admission(self):
        for issuer in (None, True, -1, 0, protection.ACTIONS_ID):
            with self.assertRaises(ValueError):
                protection.profile(issuer)
        with self.assertRaises(ValueError):
            protection.profile(202, "*")
        profile = protection.profile(202, "sandbox")
        self.assertEqual(profile["enforcement"], "disabled")
        self.assertEqual(profile["conditions"]["ref_name"]["include"], ["refs/heads/sandbox"])
        self.assertEqual(protection.audit(profile, profile), ["enforcement"])

    def test_reject_bypass_incomplete_review_weak_checks_and_wrong_sources(self):
        expected = protection.profile(202)
        actual = deepcopy(expected)
        actual["enforcement"] = "active"
        self.assertEqual(protection.audit(actual, expected), [])
        personal = json.loads((ROOT / "delivery/examples/personal-main-ruleset.json").read_text())
        self.assertIn(protection.ADMISSION, protection.audit(personal, expected))
        for key in ("bypass_actors", "conditions", "target"):
            with self.subTest(key=key):
                self.assertIn(key, protection.audit({**actual, key: None}, expected))
        for index in range(len(actual["rules"])):
            changed = deepcopy(actual)
            rule = changed["rules"].pop(index)
            self.assertIn(rule["type"], protection.audit(changed, expected))
            for key in rule.get("parameters", {}):
                changed = deepcopy(actual)
                del changed["rules"][index]["parameters"][key]
                self.assertTrue(protection.audit(changed, expected), key)
        checks = actual["rules"][-1]["parameters"]["required_status_checks"]
        checks.reverse()
        self.assertEqual(protection.audit(actual, expected), [])
        checks[0]["integration_id"] = protection.ACTIONS_ID
        self.assertIn(protection.ADMISSION, protection.audit(actual, expected))
        checks.append({"context": protection.ADMISSION, "integration_id": 202})
        self.assertIn(protection.ADMISSION, protection.audit(actual, expected))

    def test_shared_assets_and_control_paths_have_reviewers(self):
        owners = (ROOT / ".github/CODEOWNERS").read_text().splitlines()
        for pattern in ("/templates/", "/components/", "/delivery/template-locks/",
                        "/delivery/examples/template-integrity/", "/.github/", "/scripts/checks/",
                        "/scripts/delivery/", "/tests/", "/delivery/standard/"):
            self.assertTrue(any(line.startswith(pattern + " @") for line in owners), pattern)
