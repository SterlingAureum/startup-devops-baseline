"""Contract checks exercise the installed code from outside the source tree."""
from copy import deepcopy
import json
import subprocess
import tempfile
import unittest
from pathlib import Path

from fixtures import REQUESTS, make_dev
from startup_devops_baseline.application.preview import plan
from startup_devops_baseline.contracts.io import Invalid, canonical, parse, validate, verify_report
from support import Installed, checksum


class WireTests(unittest.TestCase):
    def test_identifiers_and_nonfinite_numbers(self):
        good = {"schema_version": "delivery-request/v1", "action": "deliver", "request_id": "r",
                "instance_id": "service", "selection": {"build_id": "b", "purpose": "daily"}}
        validate("request", good)
        for field in ("request_id", "instance_id", "build_id"):
            value = json.loads(canonical(good))
            (value["selection"] if field == "build_id" else value)[field] += "\n"
            with self.assertRaises(Invalid):
                validate("request", value)
        for data in (b"NaN", b"Infinity", b"1e5000", b'{"a":{"x":1,"x":1}}', b"\xff"):
            with self.assertRaises(Invalid):
                parse(data)

    def test_bad_request_stops_before_context(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "invalid"
            path.write_bytes(b'{"actor":"must-not-echo"}')
            p = subprocess.run(["sdb", "plan", "--context", "absent", "--request", path],
                               capture_output=True, timeout=10)
            self.assertEqual((p.returncode, p.stdout), (2, b""))
            self.assertNotIn(b"must-not-echo", p.stderr)


class Rejections(Installed):
    def test_untrusted_requests(self):
        request = REQUESTS["D01"]
        cases = {
            "write_path": dict(request, path="customer-chosen"),
            "identity": dict(request, actor="admin"),
            "unknown_version": dict(request, schema_version="delivery-request/v2"),
            "new_action": dict(request, action="override"),
            "unauthorized_input": dict(request, selection=dict(request["selection"], script="do-something")),
            "duplicate_key": json.dumps(request).replace('"purpose":', '"purpose":"daily","purpose":'),
        }
        for name, invalid in cases.items():
            with self.subTest(case=name):
                p = self.preview({}, invalid)
                self.assertEqual((p.returncode, p.stdout), (2, b""))
                self.assertEqual(p.stderr, b"Invalid delivery request.\n")

    def test_recompute_instead_of_trusting_a_well_formed_report(self):
        ctx = make_dev(self.root)
        request = REQUESTS["D01"]
        p = self.preview(ctx, request)
        observed = parse(p.stdout)
        trusted, _ = plan(ctx, request)
        self.assertEqual(trusted["decision"], "ready")
        self.assertEqual(verify_report(p.stdout, p.returncode, trusted), trusted)
        for name, mutate, schema_valid in [
            ("wrong_request", lambda r, s: r.update(request_id="other"), True),
            ("wrong_revision", lambda r, s: r["snapshots"][0].update(commit="e" * 40), True),
            ("missing_verification", lambda r, s: s["scope"].update(verify_after_merge=[]), True),
            ("broader_scope", lambda r, s: s["scope"]["allowed"].append("another"), True),
            ("wrong_repo", lambda r, s: s["target"].update(repository="other"), True),
            ("different_change", lambda r, s: s["changes"][0].update(after="unapproved"), True),
            ("extra_field", lambda r, s: r.update(override=True), False),
            ("no_digest", lambda r, s: r.pop("review_digest"), False),
            ("new_change_type", lambda r, s: s["changes"][0].update(field="grace"), False),
        ]:
            with self.subTest(case=name):
                report = deepcopy(observed)
                mutate(report, report["summary"])
                if "review_digest" in report:
                    report["review_digest"] = checksum(report["summary"])
                if schema_valid:
                    validate("plan", report)
                else:
                    with self.assertRaises(Invalid):
                        validate("plan", report)
                with self.assertRaises(Invalid):
                    verify_report(canonical(report), 0, trusted)
        for data, code in [(p.stdout, 1), (p.stdout[:-4], 0), (p.stdout * 2, 0)]:
            with self.assertRaises(Invalid):
                verify_report(data, code, trusted)
