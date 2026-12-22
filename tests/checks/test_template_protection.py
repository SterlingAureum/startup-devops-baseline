"""Offline ruleset profile and repository review coverage."""
from copy import deepcopy
import json
from pathlib import Path
import sys
import unittest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts/checks"))
import template_protection as protection


class TemplateProtectionTests(unittest.TestCase):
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
