"""Offline HTTP discovery and checks. All responses are synthetic."""
from copy import deepcopy
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts/delivery"))
from common import Rejected
import runtime_http as http
import runtime_verify
from .test_runtime_verify import fixture, lookup, owner


class HTTPTests(unittest.TestCase):
    def setUp(self):
        self.target, self.data = fixture()
        self.workload = self.data["weather"]
        self.probe = {"port": "web", "path": "/healthz"}
        self.workload["spec"]["template"]["spec"]["containers"][0].update(
            ports=[{"name": "web", "containerPort": 8081}], readinessProbe={"httpGet": self.probe})
        self.service = {"apiVersion": "v1", "kind": "Service",
                        "metadata": {"name": "forecast", "namespace": "apps", "uid": "svc", "labels": {"app": "wx"}},
                        "spec": {"selector": {"app": "weather"}, "ports": [
                            {"name": "frontend", "port": 80, "targetPort": "web"}]}}
        self.monitor = {"kind": "ServiceMonitor", "metadata": {"name": "custom"},
                        "spec": {"selector": {"matchLabels": {"app": "wx"}},
                                 "endpoints": [{"port": "frontend", "path": "/stats"}]}}
        self.docs = [self.service, self.monitor]
        self.target["http"] = self.discover()
        self.target["http_checks"] = http.options(self.target["http"], "status=up", "rain_total")
        self.data["weather-dev"]["status"]["resources"].append(
            {"kind": "Service", "name": "forecast", "namespace": "apps", "status": "Synced"})
        self.data["forecast"] = self.service
        self.data["pods"]["items"][0]["metadata"]["uid"] = "p1"
        self.backend = {"conditions": {"ready": True}, "targetRef": {
            "kind": "Pod", "name": "weather-one", "namespace": "apps", "uid": "p1"}}
        self.slice = {"metadata": {"namespace": "apps", "labels": {"kubernetes.io/service-name": "forecast"},
                                  "ownerReferences": owner("Service", "svc")},
                      "ports": [{"name": "frontend", "port": 8081}], "endpoints": [self.backend]}
        self.data["endpointslices"] = {"items": [self.slice]}
        self.responses = {"/healthz": b'{"status":"up","private":"hidden"}', "/stats": b'rain_total{site="x"} 0.0\n'}
        self.calls = []

    def discover(self):
        return http.discover(self.docs, self.workload, "apps", "web")

    def get(self, path, *, raw=False):
        if raw:
            prefix = "/api/v1/namespaces/apps/services/forecast:frontend/proxy"
            self.assertTrue(path.startswith(prefix))
            self.calls.append(path[len(prefix):])
            return self.responses[self.calls[-1]]
        return lookup(self.data)(path)

    def verify(self):
        return runtime_verify.verify_once(self.get, self.target)

    def test_http_and_exact_zero_sample_without_payload(self):
        result = self.verify()
        self.assertEqual(self.calls, ["/healthz", "/stats"])
        self.assertEqual(result["http"]["metric"], "rain_total")
        self.assertNotIn("hidden", json.dumps(result))

    def test_optional_http_without_monitor_or_json(self):
        self.docs.pop()
        self.target["http"] = self.discover()
        self.target["http_checks"] = http.options(self.target["http"], None, None)
        self.responses["/healthz"] = b"ok"
        self.assertNotIn("metric", self.verify()["http"])
        self.assertEqual(self.calls, ["/healthz"])
        with self.assertRaises(Rejected):
            http.options(self.target["http"], None, "rain_total")

    def test_ambiguous_services_require_declared_stable_route(self):
        canary = deepcopy(self.service)
        canary["metadata"]["name"] = "canary"
        self.docs.append(canary)
        self.assertIsNone(self.discover())
        self.workload["spec"]["strategy"] = {"canary": {"stableService": "forecast"}}
        self.assertEqual(self.discover()["service"], "forecast")

    def test_no_custom_destinations_or_ambiguous_metrics_paths(self):
        for change in ({"path": "//example.org"}, {"path": "/../other"}, {"path": "/a?key=private"},
                       {"path": "/%2e%2e"}, {"scheme": "HTTPS"}, {"host": "example.org"}, {"port": 8099},
                       {"httpHeaders": [{"name": "X-Foo", "value": "x"}]}):
            with self.subTest(change=change), patch.dict(self.probe, change):
                self.assertIsNone(self.discover())
        self.monitor["spec"]["endpoints"].append({"port": "frontend", "path": "/other"})
        self.assertIsNone(self.discover()["metrics_path"])
        for args in ((None, None, None), (self.target["http"], "bad", None), (self.target["http"], None, "rain.*")):
            with self.assertRaises(Rejected):
                http.options(*args)

    def test_no_proxy_call_for_unowned_stale_or_wrong_port_endpoints(self):
        for obj, mutation in ((self.backend["targetRef"], {"uid": "different"}),
                              (self.backend["conditions"], {"ready": False}),
                              (self.slice["metadata"], {"ownerReferences": []}),
                              (self.slice["ports"][0], {"port": 8099}),
                              (self.data["weather-dev"]["status"], {"resources": []}),
                              (self.service["spec"], {"selector": {"app": "foreign"}}),
                              (self.service["spec"]["ports"][0], {"targetPort": "other"})):
            with self.subTest(mutation=mutation), patch.dict(obj, mutation), self.assertRaises(Rejected):
                self.verify()
        self.assertEqual(self.calls, [])

    def test_wrong_json_and_false_metric_matches_fail(self):
        for sample in (b"# HELP rain_total abc", b"rain_total_count 10", b"rain_total", b"rain_total garbage"):
            with self.subTest(sample=sample), patch.dict(self.responses, {"/stats": sample}), self.assertRaises(Rejected):
                self.verify()
        self.responses["/healthz"] = b'{"status":"down"}'
        with self.assertRaisesRegex(Rejected, "JSON mismatch"):
            self.verify()

    def test_service_replacement_during_probe_fails(self):
        def read(path, **kwargs):
            if kwargs.get("raw"):
                self.service["metadata"]["uid"] = "new"
                self.slice["metadata"]["ownerReferences"] = owner("Service", "new")
            return self.get(path, **kwargs)
        with self.assertRaisesRegex(Rejected, "changed during"):
            runtime_verify.verify_once(read, self.target)

    def test_bad_image_blocks_probe(self):
        self.data["pods"]["items"][0]["status"]["containerStatuses"][0]["imageID"] = "sha256:" + "0" * 64
        with self.assertRaisesRegex(Rejected, "digest"):
            self.verify()
        self.assertEqual(self.calls, [])
