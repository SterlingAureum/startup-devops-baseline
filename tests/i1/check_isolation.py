"""Engineering invariants beyond the delivery decision cases."""
import hashlib
import os
from pathlib import Path
import subprocess
import sys
from unittest.mock import patch

from startup_devops_baseline.adapters.process import run
from startup_devops_baseline.contracts.io import parse
from fixtures import (BLUE, GREEN, REQUESTS, git, kustomization, make_dev, put, repin,
                      target_path)
from support import Installed


def snapshot(root):
    """Compare bytes including tracked, untracked, staged, index, refs and logs."""
    return {p.relative_to(root): (p.stat().st_mode, hashlib.sha256(p.read_bytes()).digest())
            for p in root.rglob("*") if p.is_file()}


class Isolation(Installed):
    def setUp(self):
        super().setUp()
        self.repos = self.root / "repos"
        self.ctx = make_dev(self.repos)

    def test_offline_child(self):
        script = ("import socket, sys\ntry:\n    socket.socket()\n"
                  "except PermissionError:\n    sys.exit(0)\nsys.exit(1)")
        subprocess.run([sys.executable, "-I", "-c", script], check=True, timeout=5)

    def test_dirty_worktree_repeatability_and_both_entry_points(self):
        spec = self.ctx["repos"]["target"]
        target = Path(spec["path"])
        put(target / "untracked", "local scratch")
        put(target_path(self.ctx) / "values/release.yaml", "staged")
        git(target, "add", "-u")
        put(target_path(self.ctx) / "values/target.yaml", "unstaged")
        git(target, "tag", "dev", spec["commit"])
        before = snapshot(self.repos)
        p = self.preview(self.ctx, REQUESTS["D01"])
        q = self.preview(self.ctx, REQUESTS["D01"], module=True)
        self.assertEqual((p.returncode, q.returncode, p.stderr, q.stderr), (0, 0, b"", b""))
        self.assertEqual(p.stdout, q.stdout)
        self.assertEqual(parse(p.stdout)["decision"], "ready")
        text = self.preview(self.ctx, REQUESTS["D01"], output="text")
        self.assertIn(b"READ ONLY", text.stdout)
        self.assertIn(b"orders-dev-blue-worker  consumer", text.stdout)
        self.assertIn(b"Unchanged   orders-dev-green", text.stdout)
        self.assertEqual(snapshot(self.repos), before)
        self.assertEqual(list(self.empty.iterdir()), [])

    def test_read_only_inspection(self):
        put(self.config, self.ctx)
        p = self.invoke("inspect", "--context", self.name, "--output", "json")
        self.assertEqual(p.returncode, 0)
        view = parse(p.stdout)
        self.assertEqual({e["instance"] for e in view["entries"]}, {BLUE, GREEN})
        self.assertEqual({s["role"] for s in view["snapshots"]}, {"target", "installation", "control"})
        self.assertNotIn("decision", view)

    def test_ambiguous_or_unauthorized_context(self):
        for args in [("--context", "../credentials"), ("--context", self.name, "--revision", "other"),
                     ("--repo", self.repos, "--context", self.name)]:
            p = self.invoke("inspect", *args)
            self.assertEqual((p.returncode, p.stdout), (2, b""))
        put(self.empty / (self.name + ".json"), self.ctx)
        p = self.invoke("inspect", "--context", self.name)
        self.assertEqual((p.returncode, p.stdout), (1, b""))
        self.ctx.pop("policy")
        self.verify(self.ctx, REQUESTS["D01"], "unknown", "authorization_unconfirmed")

    def test_link_in_snapshot(self):
        (target_path(self.ctx) / "outside").symlink_to(self.root)
        repin(self.ctx)
        self.verify(self.ctx, REQUESTS["D01"], "unknown", "unsafe_path")

    def test_remote_resource_and_plugins(self):
        path = target_path(self.ctx, GREEN) / "kustomization.yaml"
        put(path, kustomization(resources=["https://example.invalid/untrusted.yaml"]))
        repin(self.ctx)
        self.verify(self.ctx, REQUESTS["D01"], "unknown", "unsafe_path")
        put(path, kustomization(resources=["workload.yaml"], generators=["plugin.yaml"]))
        repin(self.ctx)
        self.verify(self.ctx, REQUESTS["D01"], "unknown", "unsupported_dependency")

    def test_duplicate_yaml_and_sensitive_render_errors(self):
        marker = "PRIVATE_DO_NOT_PRINT"
        chart = target_path(self.ctx) / "chart/templates"
        put(chart / "private.yaml", '{{ fail "' + marker + '" }}')
        repin(self.ctx)
        p = self.preview(self.ctx, REQUESTS["D01"], env={**os.environ, "PRIVATE_TEST": marker})
        self.assertEqual(p.returncode, 4)
        self.assertNotIn(marker.encode(), p.stdout + p.stderr)
        self.assertNotIn(str(self.repos).encode(), p.stdout + p.stderr)
        put(target_path(self.ctx) / "values/release.yaml", "field: 1\nfield: 2")
        (chart / "private.yaml").unlink()
        repin(self.ctx)
        self.verify(self.ctx, REQUESTS["D01"], "unknown", "render_unresolved")

    def test_timeout_and_missing_executable(self):
        tool = self.root / "helm"
        put(tool, '#!/bin/sh\nexec /bin/sleep 30')
        tool.chmod(0o700)
        with patch.dict(os.environ, PATH=str(self.root)):
            with self.assertRaisesRegex(RuntimeError, "timeout"):
                run("helm", ["version"], cwd=self.root, failure="tool_unavailable", timeout=0.2)
        env = dict(os.environ, PATH=str(Path(sys.executable).parent))
        p = self.preview(self.ctx, REQUESTS["D01"], env=env)
        self.assertEqual((p.returncode, p.stdout), (1, b""))

    def test_subprocess_credentials_and_arguments(self):
        marker = "REDaction_TEST"
        tool = self.root / "git"
        put(tool, '#!/bin/sh\n/usr/bin/env')
        tool.chmod(0o700)
        with patch.dict(os.environ, PATH=str(self.root), GH_TOKEN=marker, AWS_PROFILE=marker,
                        KUBECONFIG=marker, GIT_DIR=marker, HELM_CONFIG_HOME=marker):
            data = run("git", ["--version"], cwd=self.root, failure="tool_unavailable")
        self.assertNotIn(marker.encode(), data)
        self.assertIn(b"KUBECONFIG=/dev/null", data)
        self.assertIn(b"GIT_ALLOW_PROTOCOL=\n", data)
        with self.assertRaises(ValueError):
            run("sh", [], cwd=self.root, failure="tool_unavailable")

    def test_removed_worker_and_wrong_binding(self):
        path = target_path(self.ctx) / "chart/templates/worker.yaml"
        path.unlink()
        repin(self.ctx)
        self.verify(self.ctx, REQUESTS["D01"], "blocked", "image_binding_incomplete")
        self.ctx["state"][BLUE]["image_bindings"] = [[BLUE, "incorrect"]]
        self.verify(self.ctx, REQUESTS["D01"], "blocked", "image_binding_incomplete")
