"""Common CLI harness. Use only a disposable, isolated virtual environment."""
from hashlib import sha256
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
import uuid

from startup_devops_baseline.contracts.io import parse, validate
from fixtures import put


def checksum(value):
    data = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    return "sha256:" + sha256(data).hexdigest()


class Installed(unittest.TestCase):
    def setUp(self):
        self.assertNotEqual(sys.prefix, sys.base_prefix)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.name = "test-" + uuid.uuid4().hex
        self.config = Path(sys.prefix) / "etc/sdb/contexts" / (self.name + ".json")
        self.addCleanup(self.config.unlink, missing_ok=True)
        self.request = self.root / "request.json"
        self.empty = self.root / "empty"
        self.empty.mkdir()

    def invoke(self, *args, module=False, **options):
        cmd = [sys.executable, "-I", "-m", "startup_devops_baseline"] if module else ["sdb"]
        return subprocess.run([*cmd, *args], capture_output=True, timeout=90, cwd=self.empty, **options)

    def preview(self, ctx, request, *, output="json", **options):
        put(self.config, ctx)
        put(self.request, request)
        return self.invoke("plan", "--context", self.name, "--request", self.request,
                           "--output", output, **options)

    def verify(self, ctx, request, decision, reason=None):
        p = self.preview(ctx, request)
        self.assertEqual(p.stderr, b"")
        report = validate("plan", parse(p.stdout))
        self.assertEqual((report["decision"], report["reasons"]),
                         (decision, [reason] if reason else []))
        self.assertEqual(p.returncode, dict(ready=0, noop=0, blocked=3, unknown=4)[decision])
        self.assertEqual(report["request_id"], request["request_id"])
        for snap in report["snapshots"]:
            role = snap["role"]
            if role in ctx["repos"]:
                spec = ctx["repos"][role]
                self.assertEqual(snap, dict(role=role, repository=spec["name"],
                                            commit=spec["commit"], ref=spec["ref"]))
        summary = report["summary"]
        self.assertEqual(report["review_digest"], checksum(summary) if decision == "ready" else None)
        if decision in {"unknown", "blocked"}:
            self.assertIsNone(summary)
        else:
            instance = request["instance_id"]
            self.assertEqual(summary["instance_id"], instance)
            self.assertEqual(summary["action"], request["action"])
            self.assertEqual(summary["selection_digest"], checksum(request["selection"]))
            self.assertEqual(summary["required_reviews"], ctx["policy"]["required_reviews"])
            self.assertEqual(summary["policy_digest"], checksum(ctx["policy"]))
            self.assertIsNone(summary["qualification_digest"])
            self.assertIsNone(summary["release"])
            self.assertEqual(summary["app_id"], ctx["state"][instance]["app"])
            affected = [instance] if decision == "ready" else []
            self.assertEqual(summary["scope"], dict(allowed=[instance], affected=affected,
                verify_after_merge=affected, possible=[f"clusters/lab-dev/workloads/{instance}.yaml"]))
            roles = ["installation"] + (["source"] if request["action"] == "deliver" else [])
            self.assertEqual([s["role"] for s in report["snapshots"]], roles + ["target", "control"]
                             + (["candidate"] if "candidate_commit" in ctx else []))
        return report
