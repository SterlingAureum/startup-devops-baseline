import json
import os
from pathlib import Path
import sys
import tempfile
import unittest

import yaml

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts/ops"))
from aws_preflight import cluster_children, render_directory


class ProjectPrefixTests(unittest.TestCase):
    def test_root_persists_patches_for_reconciliation(self):
        for profile in ("profiles/dev-alb-http", "overlays/test"):
            root = yaml.safe_load((ROOT / "clusters/aws" / profile / "root-app.yaml").read_text())
            stage = profile.split("/")[1].split("-")[0]
            cluster = "orbitlab-" + stage
            apps = cluster_children(root, stage, cluster)
            self.assertEqual(apps["aws-load-balancer-controller"]["spec"]["source"]["helm"]
                             ["valuesObject"]["clusterName"], cluster)
            # Exercise the root's persisted patches on subsequent reconciliations.
            source = root["spec"]["source"]
            with tempfile.TemporaryDirectory() as tmp:
                overlay = {"resources": [os.path.relpath(ROOT / source["path"], tmp)], **source["kustomize"]}
                (Path(tmp) / "kustomization.yaml").write_text(yaml.safe_dump(overlay))
                docs = render_directory(tmp)
            self.assertNotIn("startup-devops-baseline-" + stage, json.dumps(docs))
            nodes = [d["spec"] for d in docs if d["kind"] == "EC2NodeClass"]
            self.assertTrue(nodes)
            for node in nodes:
                self.assertEqual(node["role"], cluster + "-karpenter-node-role")
                self.assertEqual(node["tags"]["Project"], "orbitlab")
