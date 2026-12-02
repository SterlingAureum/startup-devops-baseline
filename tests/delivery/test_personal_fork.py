import contextlib
import io
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

import yaml

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts/delivery"))
import common
import gitops
import prepare_personal_fork as fork


class PersonalForkTests(unittest.TestCase):
    def test_fork_urls_and_repeatable_local_edit(self):
        slug = "Example/renamed"
        dest = "https://github.com/" + slug + ".git"
        for remote in (dest, "git@github.com:" + slug, "ssh://git@github.com/" + slug):
            self.assertEqual(fork.origin_url(remote), dest)
        for remote in (fork.UPSTREAM, "https://example.org/" + slug, "https://user@github.com/" + slug):
            with self.assertRaises(ValueError):
                fork.origin_url(remote)
        with tempfile.TemporaryDirectory() as tmp, contextlib.redirect_stdout(io.StringIO()):
            root = Path(tmp)
            subprocess.run(["git", "init", "-q", tmp], check=True)
            path = root / "clusters/aws/root.yaml"
            path.parent.mkdir(parents=True)
            original = fork.UPSTREAM + "\nhttps://argoproj.github.io/argo-helm\n"
            path.write_text(original)
            subprocess.run(["git", "add", "clusters"], cwd=root, check=True)
            self.assertEqual(fork.prepare(root, dest, True), 1)
            self.assertEqual(path.read_text(), original)
            self.assertEqual(fork.prepare(root, dest, False), 1)
            self.assertEqual(path.read_text(), original.replace(fork.UPSTREAM, dest))
            self.assertEqual(fork.prepare(root, dest, False), 0)

    @unittest.skipUnless(shutil.which("helm") and shutil.which("kubectl"), "requires Helm and kubectl")
    def test_personal_profile_renders_only_http_and_keeps_canary_analysis(self):
        cfg = common.config()
        manifest = cfg["environments"]["aws-dev"]["personal_http_root"]
        docs = list(yaml.safe_load_all(gitops.render_root(cfg, "aws-dev", manifest, database_mode="none")))
        ingress = next(d for d in docs if d["kind"] == "Ingress")
        annotations = ingress["metadata"]["annotations"]
        self.assertEqual(annotations["alb.ingress.kubernetes.io/listen-ports"], '[{"HTTP":80}]')
        self.assertFalse(any("ssl-" in key or "certificate" in key for key in annotations))
        self.assertTrue(all("host" not in rule for rule in ingress["spec"]["rules"]))
        rollout = next(d for d in docs if d["kind"] == "Rollout")
        strategy = rollout["spec"]["strategy"]["canary"]
        self.assertEqual(strategy["trafficRouting"]["alb"]["ingress"], ingress["metadata"]["name"])
        self.assertTrue(any("analysis" in step for step in strategy["steps"]))
