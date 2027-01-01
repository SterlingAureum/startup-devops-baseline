"""Contract checks exercise the installed code from outside the source tree."""
import json
import subprocess
import tempfile
import unittest
from pathlib import Path

from startup_devops_baseline.contracts.io import Invalid, canonical, parse, validate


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
