from contextlib import redirect_stderr, redirect_stdout
import io
import json
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts/ops"))
import aws_deploy
import cli
import ops_log
from configuration import EXAMPLE_CONFIG, OpsError


class LifecycleLoggingTests(unittest.TestCase):
    def test_default_writes_verbose_reads_and_original_arguments(self):
        read = ["terraform", "-chdir=/private dir", "state", "pull"]
        write = ["terraform", "-chdir=/private dir", "apply", "/tmp/example plan"]
        def execute(argv):
            return subprocess.CompletedProcess(argv, 0, stdout="private snapshot")
        tool = Mock(side_effect=execute)
        for verbose in (True, False):
            with self.subTest(verbose=verbose), redirect_stderr(io.StringIO()) as trace, ops_log.session("dev", "up", verbose):
                self.assertEqual(ops_log.invoke(tool, read).stdout, "private snapshot")
                ops_log.invoke(tool, write)
                tool.assert_called_with(write)
                self.assertEqual("state pull" in trace.getvalue(), verbose)
                self.assertIn("apply '/tmp/example plan'", trace.getvalue())
                self.assertNotIn("private snapshot", trace.getvalue())

    def test_redaction_covers_failures_and_private_input(self):
        marker = "payload-which-must-remain-private"
        cases = [
            (["terraform", "plan", "-var=x=" + marker], False),
            (["terraform", "init", "-backend-config=secret_key=" + marker], False),
            (["kubectl", "-n", "apps", "patch", "service/test", "-p", marker], False),
            (["kubectl", "apply", "-f", "https://example.org/?auth=" + marker], False),
            (["aws", "secretsmanager", "put-secret-value", "--secret-string", marker], True),
        ]
        for argv, private in cases:
            with self.subTest(tool=argv[0]), ops_log.session("dev", "up", True), redirect_stderr(io.StringIO()) as trace:
                tool = Mock(side_effect=subprocess.CalledProcessError(2, argv, stderr=marker))
                with self.assertRaises(OpsError) as failure:
                    ops_log.invoke(tool, argv, private=private, input=marker, env={"TOKEN": marker})
                tool.assert_called_once_with(argv, input=marker, env={"TOKEN": marker})
                self.assertNotIn(marker, trace.getvalue() + str(failure.exception))
                self.assertIn("exit 2", trace.getvalue())

    def test_captured_diagnostics_preserve_aws_and_kubernetes_retry_signals(self):
        code = "(NoSuchBucket) when calling the GetBucketTagging operation"
        result = subprocess.CompletedProcess([], 1, stderr=code + ": private-body")
        with patch("aws_deploy.subprocess.run", return_value=result):
            with self.assertRaises(OpsError) as failure:
                aws_deploy.run(["aws", "s3api", "get-bucket-tagging"], {})
            self.assertIn(code, str(failure.exception))
            self.assertNotIn("private-body", str(failure.exception))
        diagnostic = ops_log.error_detail(["kubectl"], "test failed resourceVersion: private-body", private=False)
        self.assertEqual(diagnostic, "resourceVersion test failed")

    def test_aws_dry_run_distinguishes_preview_and_apply(self):
        args = ["up", "--config", str(EXAMPLE_CONFIG), "--env", "aws-dev", "--dry-run", "--verbose"]
        for preview in (True, False):
            confirm = [] if preview else ["--confirm", "startup-devops-baseline-dev"]
            with self.subTest(preview=preview), redirect_stdout(io.StringIO()) as output, redirect_stderr(io.StringIO()) as trace:
                self.assertEqual(cli.main(args + confirm), 0)
                report = json.loads(output.getvalue())
                self.assertFalse(report["executed"])
                self.assertEqual(any("apply the saved" in step for step in report["steps"]), not preview)
                self.assertEqual("refresh dedicated kubeconfig" in report["steps"], not preview)
                self.assertNotIn("[run]", trace.getvalue())
