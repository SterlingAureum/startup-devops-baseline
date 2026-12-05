from contextlib import redirect_stdout
import base64
import io
import json
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import Mock

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts/ops"))
import local_grafana as grafana


def reply(value=None):
    return subprocess.CompletedProcess([], 0, "" if value is None else json.dumps(value), "")


class LocalGrafanaTests(unittest.TestCase):
    def setUp(self):
        self.data = {key: base64.b64encode(key.encode()).decode() for key in grafana.KEYS}

    def test_fresh_cluster_and_repeat(self):
        kube = Mock(side_effect=[reply(), reply(), reply(), reply(), reply()])
        with redirect_stdout(io.StringIO()) as log:
            grafana.ensure_secret(kube, "observability")
        creates = [json.loads(call.kwargs["input"]) for call in kube.call_args_list if "input" in call.kwargs]
        self.assertEqual([obj["kind"] for obj in creates], ["Namespace", "Secret"])
        values = creates[1]["stringData"]
        self.assertEqual(values["admin-user"], "admin")
        self.assertGreater(len(values["admin-password"]), 32)
        self.assertNotIn(values["admin-password"], log.getvalue())
        kube = Mock(return_value=reply({"data": self.data}))
        grafana.ensure_secret(kube, "observability")
        self.assertEqual(kube.call_count, 1)

    def test_upgrade_copies_only_admin_keys(self):
        old = {"data": {**self.data, "extra": "unused"}, "metadata": {"labels": {"managed": "argo"}}}
        kube = Mock(side_effect=[reply(), reply("observability"), reply(old), reply()])
        grafana.ensure_secret(kube, "observability")
        obj = json.loads(kube.call_args.kwargs["input"])
        self.assertEqual(obj["data"], self.data)
        self.assertEqual(obj["metadata"], {"name": grafana.ADMIN_SECRET, "namespace": "observability"})

    def test_invalid_existing_credentials_abort_without_write(self):
        for replies in ([reply({"data": {}})], [reply(), reply("observability"), reply({"data": {}})]):
            kube = Mock(side_effect=replies)
            with self.assertRaises(grafana.OpsError):
                grafana.ensure_secret(kube, "observability")
            self.assertFalse(any(call.args[0] == "create" for call in kube.call_args_list))

    def test_concurrent_create_validates_winner(self):
        race = subprocess.CalledProcessError(1, ["kubectl"], stderr="Error from server (AlreadyExists)")
        kube = Mock(side_effect=[reply(), reply("observability"), reply(), race, reply({"data": self.data})])
        grafana.ensure_secret(kube, "observability")
        self.assertIn(grafana.ADMIN_SECRET, kube.call_args.args)
