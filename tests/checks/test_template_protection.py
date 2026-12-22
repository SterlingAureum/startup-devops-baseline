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
