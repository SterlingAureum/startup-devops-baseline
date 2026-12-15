"""Offline Kubernetes observations for the read-only verifier."""
from copy import deepcopy
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from threading import Thread
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts/delivery"))
import common
import runtime_verify as verify
import verification

REV = "b" * 40
DIGEST = "sha256:" + "a" * 64
IMAGE = "registry.example:5000/another-team/weather@" + DIGEST
REPO = "https://example.invalid/ops/config.git"
ARGO = "argoproj.io/v1alpha1"


def owner(kind, uid):
    return [{"kind": kind, "uid": uid, "controller": True}]


def fixture(rollout=False):
    kind, api = ("Rollout", ARGO) if rollout else ("Deployment", "apps/v1")
    target = {"environment": "aws-dev", "revision": REV, "target_revision": "main",
              "repository": REPO, "root_application": "root", "argocd_application": "weather-dev",
              "argocd_namespace": "cd", "namespace": "apps", "profile": "profiles/dev",
              "source_path": "apps/weather/kustomize", "renderer": "helm" if rollout else "kustomize",
              "environment_annotation": "test/environment", "source_commit": "c" * 40 if rollout else None,
              "workload": {"api_version": api, "kind": kind, "name": "weather", "container": "web"},
              "image": {"reference": IMAGE, "digest": DIGEST}}

    def application(name, path, ns, resource, group, managed):
        return {"apiVersion": ARGO, "kind": "Application",
                "metadata": {"namespace": "cd", "name": name, "uid": name},
                "spec": {"source": {"targetRevision": "main", "repoURL": REPO, "path": path},
                         "destination": {"namespace": ns, "server": "https://kubernetes.default.svc"}},
                "status": {"sync": {"status": "Synced", "revision": REV}, "health": {"status": "Healthy"},
                           "resources": [{"group": group, "kind": resource, "name": managed,
                                          "namespace": ns, "status": "Synced"}]}}

    root = application("root", target["profile"], "cd", "Application", "argoproj.io", "weather-dev")
    child = application("weather-dev", target["source_path"], "apps", kind, api.split("/")[0], "weather")
    template = {"metadata": {"labels": {"app": "weather"}},
                "spec": {"containers": [{"name": "web", "image": IMAGE}]}}
    workload = {"metadata": {"name": "weather", "namespace": "apps", "generation": 3, "uid": "w1"},
                "kind": kind, "apiVersion": api,
                "spec": {"replicas": 1, "selector": {"matchLabels": {"app": "weather"}}, "template": template},
                "status": {"observedGeneration": "3", "updatedReplicas": 1, "availableReplicas": 1,
                           "readyReplicas": 1, "replicas": 1}}
    if rollout:
        workload["status"].update(phase="Healthy", currentPodHash="stable", stableRS="stable")
        template["metadata"]["annotations"] = {"test/environment": "aws-dev",
                                               "platform.startup.dev/source-commit": target["source_commit"]}
        template["metadata"]["labels"]["rollouts-pod-template-hash"] = "stable"
    rs = {"metadata": {"namespace": "apps", "uid": "rs1", "ownerReferences": owner(kind, "w1")}}
    pod = deepcopy(template)
    pod["metadata"].update(name="weather-one", namespace="apps", ownerReferences=owner("ReplicaSet", "rs1"))
    pod["status"] = {"phase": "Running", "conditions": [{"type": "Ready", "status": "True"}],
                     "containerStatuses": [{"name": "web", "ready": True, "state": {"running": {}},
                                            "imageID": "docker-pullable://" + IMAGE}]}
    data = {"root": root, "weather-dev": child, "weather": workload,
            "replicasets": {"items": [rs]}, "pods": {"items": [pod]}}
    target["expected_refs"] = verify.expected_refs(target, "main", None)
    return target, data


def lookup(data):
    def get(path):
        return data[path.split("?")[0].split("/")[-1]]
    return get


class WorkloadVerificationTests(unittest.TestCase):
    def setUp(self):
        self.target, self.data = fixture()

    def check(self):
        return verify.verify(lookup(self.data), self.target)

    def test_external_image_without_demo_annotations_or_source_checkout(self):
        self.assertEqual(self.check()["pod_digests"], {"weather-one": DIGEST})
        with self.assertRaises(common.Rejected):
            verification.require_pass({"kind": "workload-verification", "result": "passed",
                                       "observed": self.check()}, "weather", "aws-dev")

    def test_local_tracking_and_pins_require_same_ref_and_checkout_commit(self):
        self.target.update(environment="local", target_revision="HEAD")
        for ref in ("main", "HEAD", REV, "feature/demo", "v1.0.0"):
            with self.subTest(ref=ref):
                requested = ref if ref in ("feature/demo", "v1.0.0") else None
                self.target["expected_refs"] = verify.expected_refs(self.target, "main", requested)
                for key in ("root", "weather-dev"):
                    self.data[key]["spec"]["source"]["targetRevision"] = ref
                observed = self.check()
                self.assertEqual((observed["target_revision"], observed["sync_revision"]), (ref, REV))
                for key in ("root", "weather-dev"):
                    with patch.dict(self.data[key]["status"]["sync"], revision="d" * 40), self.assertRaises(verify.Pending):
                        self.check()
                with patch.dict(self.data["weather-dev"]["spec"]["source"], targetRevision="HEAD" if ref == "main" else "main"), \
                        self.assertRaisesRegex(common.Rejected, "target ref"):
                    self.check()

    def test_wrong_or_unrequested_ref_and_cloud_override_rejected(self):
        with self.assertRaises(common.Rejected):
            verify.expected_refs(self.target, "main", "HEAD")
        self.target.update(environment="local", target_revision="HEAD")
        for invalid in ("a" * 40, "--force", "main:other"):
            with self.assertRaises(common.Rejected):
                verify.expected_refs(self.target, "main", invalid)
        self.target["expected_refs"] = verify.expected_refs(self.target, "main", "feature/demo")
        with self.assertRaisesRegex(common.Rejected, "target ref"):
            self.check()

    def test_ref_switch_during_pod_checks_rejected_even_at_same_commit(self):
        self.target.update(environment="local", target_revision="HEAD")
        self.target["expected_refs"] = verify.expected_refs(self.target, "main", None)
        def read(path):
            if "/pods?" in path:
                for key in ("root", "weather-dev"):
                    self.data[key]["spec"]["source"]["targetRevision"] = "HEAD"
            return lookup(self.data)(path)
        with self.assertRaisesRegex(common.Rejected, "target ref"):
            verify.verify_once(read, self.target)

    def test_bad_binding_sync_or_revision_rejected(self):
        for name, field, value in (
            ("root", "spec.source.path", "profiles/other"),
            ("root", "status.sync.revision", "d" * 40),
            ("root", "status.resources", []),
            ("weather-dev", "spec.source.repoURL", "https://other.invalid/fork"),
            ("weather-dev", "spec.destination.namespace", "elsewhere"),
            ("weather-dev", "status.sync.status", "OutOfSync"),
            ("weather-dev", "status.health.status", "Progressing"),
            ("weather-dev", "status.operationState", {"phase": "Running"}),
            ("weather-dev", "status.resources", []),
            ("weather", "status.observedGeneration", 2),
            ("weather", "status.updatedReplicas", 0),
            ("weather", "status.availableReplicas", 0),
            ("weather", "spec.replicas", 0),
            ("weather", "spec.paused", True)
        ):
            self.target, self.data = fixture()
            doc = self.data[name]
            *keys, last = field.split(".")
            for key in keys:
                doc = doc[key]
            doc[last] = value
            with self.subTest(name=name, field=field), self.assertRaises(common.Rejected):
                self.check()

    def test_rollout_must_finish_and_keep_its_source_identity(self):
        self.target, self.data = fixture(True)
        self.check()
        for field, value in (("stableRS", ""), ("currentPodHash", "next"), ("phase", "Paused"),
                             ("pauseConditions", [{}]), ("abort", True)):
            with self.subTest(field=field), patch.dict(self.data["weather"]["status"], {field: value}), \
                    self.assertRaises(common.Rejected):
                self.check()
        pod = self.data["pods"]["items"][0]
        with patch.dict(pod["metadata"]["labels"], {"rollouts-pod-template-hash": "old"}), \
                self.assertRaisesRegex(common.Rejected, "not stable"):
            self.check()
        self.data["weather"]["spec"]["template"]["metadata"]["annotations"].clear()
        with self.assertRaisesRegex(common.Rejected, "environment"):
            self.check()
        self.target, self.data = fixture(True)
        self.target["source_commit"] = REV
        with self.assertRaisesRegex(common.Rejected, "source commit"):
            self.check()

    def test_pod_owner_not_just_a_label_match(self):
        for resource in ("replicasets", "pods"):
            self.target, self.data = fixture()
            self.data[resource]["items"][0]["metadata"]["ownerReferences"][0]["uid"] = "foreign"
            with self.subTest(resource=resource), self.assertRaisesRegex(common.Rejected, "ownership"):
                self.check()

    def test_exact_digest_only(self):
        actual = self.data["pods"]["items"][0]["status"]["containerStatuses"][0]
        for identifier in (DIGEST, "containerd://" + DIGEST, IMAGE, "docker-pullable://" + IMAGE):
            actual["imageID"] = identifier
            self.check()
        for identifier in ("", DIGEST + "1", "sha256:" + "0" * 64, "prefix" + DIGEST):
            actual["imageID"] = identifier
            with self.subTest(identifier=identifier), self.assertRaisesRegex(common.Rejected, "imageID"):
                self.check()

    def test_unready_terminating_stale_or_extra_pods_cannot_pass(self):
        pod = self.data["pods"]["items"][0]
        for obj, change in ((pod["metadata"], {"deletionTimestamp": "now"}),
                            (pod["status"], {"conditions": []}),
                            (pod["status"]["containerStatuses"][0], {"ready": False}),
                            (pod["spec"]["containers"][0], {"image": "other@" + DIGEST}),
                            (self.data["pods"], {"items": [pod, deepcopy(pod)]}),
                            (self.data["weather"]["spec"]["template"]["spec"]["containers"][0], {"image": "old"})):
            with self.subTest(change=change), patch.dict(obj, change), self.assertRaises(common.Rejected):
                self.check()

    def test_recheck_detects_replacement(self):
        def read(path):
            if "/pods?" in path:
                self.data["weather"]["metadata"]["uid"] = "w2"
            return lookup(self.data)(path)
        with self.assertRaisesRegex(verify.Pending, "changed during"):
            verify.verify_once(read, self.target)

    def test_wait_only_retries_pending(self):
        get = lookup(self.data)
        with patch.object(verify, "verify_once", side_effect=[verify.Pending("waiting"), {}]), \
                patch.object(verify.time, "sleep") as sleep:
            self.assertEqual(verify.verify(get, self.target, 10), {})
            sleep.assert_called_once()
        with patch.object(verify, "verify_once", side_effect=common.Rejected("wrong")) as check, \
                self.assertRaises(common.Rejected):
            verify.verify(get, self.target, 10)
        check.assert_called_once()

    def test_no_ambiguous_dirty_or_unpinned_plan(self):
        for rev, targets in ((None, [self.target]), (REV, [self.target, self.target]),
                             (REV, [dict(self.target, image={"digest": None})])):
            with self.assertRaises(common.Rejected):
                verify.select({"gitops_revision": rev, "targets": targets})

    @unittest.skipUnless(shutil.which("kubectl"), "requires kubectl")
    def test_service_proxy_preserves_exact_paths_on_the_wire(self):
        requests = []

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                requests.append(self.path)
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b"ok")

            def log_message(self, *args):
                pass

        with tempfile.TemporaryDirectory() as directory, HTTPServer(("127.0.0.1", 0), Handler) as server:
            path = Path(directory) / "config"
            path.write_text(json.dumps({
                "apiVersion": "v1", "kind": "Config",
                "clusters": [{"name": "test", "cluster": {"server": f"http://127.0.0.1:{server.server_port}"}}],
                "contexts": [{"name": "chosen", "context": {"cluster": "test", "user": "fixture"}}],
                "users": [{"name": "fixture", "user": {}}],
            }))
            get = verify.reader(path, "chosen")
            prefix = "/api/v1/namespaces/apps/services/weather:http/proxy"
            paths = [prefix + suffix for suffix in ("/health", "/ready", "/metrics")]
            thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
            thread.start()
            try:
                for url in paths:
                    self.assertEqual(get(url, raw=True), b"ok")
            finally:
                server.shutdown()
                thread.join()
            self.assertEqual(requests, paths)

    def test_explicit_context_get_only_and_no_raw_failure_output(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config"
            path.touch()
            get = verify.reader(path, "chosen")
            with patch.object(subprocess, "run", return_value=subprocess.CompletedProcess([], 0, b"{}")) as run:
                self.assertEqual(get("/api/v1"), {})
                self.assertEqual(run.call_args.args[0], ["kubectl", "--kubeconfig", str(path.resolve()), "--context",
                                                        "chosen", "--request-timeout=15s", "get", "--raw", "/api/v1"])
                run.return_value = subprocess.CompletedProcess([], 1, b"", b"private-value")
                with self.assertRaises(common.Rejected) as error:
                    get("/api/v1")
                self.assertNotIn("private-value", str(error.exception))
                with self.assertRaisesRegex(common.Rejected, "services/proxy") as error:
                    get("/api/v1/namespaces/apps/services/weather:http/proxy/health", raw=True)
                self.assertNotIn("private-value", str(error.exception))
                self.assertNotIn("--request-timeout=15s", run.call_args.args[0])
                self.assertEqual(run.call_args.kwargs["timeout"], 15)
                with patch.object(subprocess, "run", side_effect=subprocess.TimeoutExpired("kubectl", 15)), \
                        self.assertRaises(verify.Pending):
                    get("/api/v1/namespaces/apps/services/weather:http/proxy/health", raw=True)
                run.return_value = subprocess.CompletedProcess([], 0, b"x" * (2 * 1024 * 1024 + 1))
                with self.assertRaisesRegex(common.Rejected, "exceeds"):
                    get("/metrics", raw=True)
