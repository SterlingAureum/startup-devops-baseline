from contextlib import nullcontext, redirect_stdout, redirect_stderr
from copy import deepcopy
import io
import json
import os
import shlex
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import yaml

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts/ops"))
import cli
from configuration import EXAMPLE_CONFIG
import configuration
import connections
import local

COMMIT = "a" * 40


def args(command="verify", *extra):
    value = cli.parser().parse_args(["--config", str(EXAMPLE_CONFIG), command, *extra])
    cli.configure(value)
    return value


def kubeconfig(cluster="startup-devops-baseline", server="https://127.0.0.1:12345"):
    name = "kind-" + cluster
    return {"apiVersion": "v1", "kind": "Config", "current-context": name,
            "clusters": [{"name": name, "cluster": {"server": server, "certificate-authority-data": "fixture-ca"}}],
            "users": [{"name": name, "user": {"client-certificate-data": "fixture-cert", "client-key-data": "fixture-key"}}],
            "contexts": [{"name": name, "context": {"cluster": name, "user": name}}]}


def application(name="custom-workload", commit=COMMIT):
    return {"apiVersion": "argoproj.io/v1alpha1", "kind": "Application", "metadata": {"name": name, "namespace": "argocd"},
            "spec": {"source": {"repoURL": "https://example.invalid/owner/config.git", "path": "apps/custom", "targetRevision": commit},
                     "destination": {"server": "https://kubernetes.default.svc", "namespace": "custom-apps"}},
            "status": {"sync": {"status": "Synced", "revision": commit}, "health": {"status": "Healthy"}}}


class ConfigurationTests(unittest.TestCase):
    def test_bootstrap_defaults_and_environment_overrides_are_independent(self):
        with tempfile.TemporaryDirectory() as tmp:
            inventory = Path(tmp) / "inventory.yaml"
            doc = configuration.load_yaml(EXAMPLE_CONFIG.read_text())
            manifest = "https://example.invalid/kind-install.yaml"
            doc["environments"]["local"]["argocd"] = {"manifest": manifest}
            inventory.write_text(yaml.safe_dump(doc))
            self.assertEqual(args("show", "--config", str(inventory)).argocd_manifest, manifest)
            override = "https://example.invalid/cli-install.yaml"
            self.assertEqual(args("show", "--config", str(inventory), "--argocd-manifest", override).argocd_manifest, override)
            defaults = configuration.load_yaml(configuration.ARGOCD_BOOTSTRAP.read_text())
            for name in ("aws-dev", "aws-test"):
                with redirect_stdout(io.StringIO()) as out:
                    self.assertEqual(cli.main(["show", "--config", str(inventory), "--env", name]), 0)
                self.assertEqual(json.loads(out.getvalue())["configuration"]["argocd"], defaults)

    def test_personal_inventory_init_and_default_selection(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {"HOME": tmp}):
            inventory = configuration.personal_inventory()
            with redirect_stderr(io.StringIO()) as error:
                self.assertEqual(cli.main(["show"]), 1)
                self.assertIn("init-config", error.getvalue())
            with redirect_stdout(io.StringIO()):
                self.assertEqual(cli.main(["init-config", "--dry-run"]), 0)
                self.assertFalse(inventory.parent.exists())
                self.assertEqual(cli.main(["init-config"]), 0)
            self.assertEqual(inventory.read_bytes(), EXAMPLE_CONFIG.read_bytes())
            self.assertEqual(stat.S_IMODE(inventory.stat().st_mode), 0o600)
            edited = inventory.read_text().replace("cluster: startup-devops-baseline", "cluster: my-kind")
            inventory.write_text(edited)
            with redirect_stdout(io.StringIO()):
                self.assertEqual(cli.main(["init-config"]), 0)
            self.assertEqual(inventory.read_text(), edited)
            with redirect_stdout(io.StringIO()) as out:
                self.assertEqual(cli.main(["show"]), 0)
                paths = json.loads(out.getvalue())["paths"]
            self.assertEqual(paths["inventory"], str(inventory))
            self.assertEqual(paths["kubeconfig"], str(connections.private_path("my-kind")))
            with redirect_stdout(io.StringIO()) as out:
                self.assertEqual(cli.main(["show", "--config", str(EXAMPLE_CONFIG)]), 0)
                self.assertEqual(json.loads(out.getvalue())["paths"]["inventory"], str(EXAMPLE_CONFIG))

    def test_dry_run_and_show_do_not_run_tools_or_write_files(self):
        for command in (["show"], ["up", "--revision", "main", "--dry-run"], ["connect", "--dry-run"],
                        ["preflight", "--check-inputs", "--revision", "main", "--dry-run"],
                        ["destroy", "--confirm", "startup-devops-baseline", "--dry-run"], ["show", "--env", "aws-dev"]):
            with self.subTest(command=command), patch.object(local, "run") as run, patch.object(cli.shutil, "which") as which, patch.object(connections, "atomic_write") as write, redirect_stdout(io.StringIO()) as output:
                self.assertEqual(cli.main(["--config", str(EXAMPLE_CONFIG), *command]), 0)
                self.assertFalse(json.loads(output.getvalue())["executed"])
                run.assert_not_called()
                which.assert_not_called()
                write.assert_not_called()

    def test_kind_preflight_declarations_need_no_tools_revision_or_cluster(self):
        with patch.object(cli.shutil, "which") as which, patch.object(local, "run") as run, redirect_stdout(io.StringIO()) as output:
            self.assertEqual(cli.main(["--config", str(EXAMPLE_CONFIG), "preflight", "--env", "local"]), 0)
            self.assertFalse(json.loads(output.getvalue())["inputs_checked"])
            which.assert_not_called()
            run.assert_not_called()

    def test_kind_preflight_requires_revision_and_up_tools_before_fetch(self):
        with patch.object(local, "source") as source, patch.object(cli.shutil, "which", return_value=None) as which:
            self.assertEqual(args("up").revision, "main")
            self.assertEqual(args("deploy", "--revision", COMMIT).revision, COMMIT)
            with tempfile.TemporaryDirectory() as tmp:
                inventory = Path(tmp) / "inventory.yaml"
                doc = yaml.safe_load(EXAMPLE_CONFIG.read_text())
                doc["environments"]["local"]["gitops"]["revision"] = None
                inventory.write_text(yaml.safe_dump(doc))
                with redirect_stderr(io.StringIO()) as error:
                    self.assertEqual(cli.main(["--config", str(inventory), "preflight", "--check-inputs"]), 1)
                    self.assertIn("--check-inputs --revision main", error.getvalue())
                    # The retry hint may resolve the Python interpreter before tool checks.
                    self.assertTrue(all(call.args == ("python3",) for call in which.call_args_list))
            with redirect_stderr(io.StringIO()) as error:
                self.assertEqual(cli.main(["--config", str(EXAMPLE_CONFIG), "preflight", "--check-inputs", "--revision", "main"]), 1)
                self.assertIn("Missing tools", error.getvalue())
            source.assert_not_called()

    def test_unimplemented_aws_commands_fail_even_for_dry_run(self):
        for command in ("status", "connect", "verify"):
            with self.subTest(command=command), patch.object(local, "run") as run, redirect_stderr(io.StringIO()):
                self.assertEqual(cli.main(["--config", str(EXAMPLE_CONFIG), command, "--env", "aws-dev", "--dry-run"]), 1)
                run.assert_not_called()

    def test_invalid_targets_fail_before_tools(self):
        for extra in (["create", "--cluster", "../prod"], ["destroy"], ["show", "--env", "missing"],
                      ["create", "--repo-url", "https://user:token@example.invalid/repo.git"],
                      ["create", "--timeout", "0"], ["status", "--kubeconfig-file", "/tmp/not-used"]):
            with self.subTest(extra=extra), patch.object(local, "run") as run, redirect_stderr(io.StringIO()):
                self.assertEqual(cli.main(["--config", str(EXAMPLE_CONFIG), *extra]), 1)
                run.assert_not_called()

    def test_old_inventory_and_conflicting_kind_targets_are_rejected_before_tools(self):
        entry = configuration.environment(EXAMPLE_CONFIG, "local")
        with tempfile.TemporaryDirectory() as tmp, patch.object(local, "run") as run:
            file = Path(tmp) / "inventory.yaml"
            for version, target, duplicate_root, message in (
                (1, "local", False, "schema_version: 2"),
                (2, None, False, "delivery_environment"),
                (2, "missing", False, "Unknown delivery environment"),
                (2, "aws-test", False, "AWS GitOps root"),
                (2, "local", True, "gitops"),
            ):
                env = deepcopy(entry)
                if target is None:
                    del env["delivery_environment"]
                else:
                    env["delivery_environment"] = target
                if duplicate_root:
                    env["gitops"]["root_manifest"] = "clusters/local/root-app.yaml"
                file.write_text(yaml.safe_dump({"schema_version": version, "environments": {"local": env}}))
                with self.subTest(version=version, target=target, duplicate=duplicate_root), redirect_stderr(io.StringIO()) as error:
                    self.assertEqual(cli.main(["up", "--config", str(file), "--revision", "main"]), 1)
                    self.assertIn(message, error.getvalue())
            run.assert_not_called()

    def test_reject_duplicate_fields_and_embedded_credentials(self):
        with self.assertRaises(configuration.OpsError):
            configuration.load_yaml("schema_version: 1\nschema_version: 2\n")
        env = configuration.environment(EXAMPLE_CONFIG, "aws-dev")
        for key in ("access_key", "secret_key", "session_token"):
            other = deepcopy(env)
            other["aws"][key] = "should-not-be-accepted"
            with self.subTest(key=key), self.assertRaises(configuration.OpsError):
                configuration.validate_environment(other)

    def test_custom_inventory_selects_cluster_and_overrides(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "environments.yaml"
            env = configuration.environment(EXAMPLE_CONFIG, "local")
            env["kind"]["cluster"] = "my-local"
            env["gitops"]["repository"] = "https://example.invalid/team/gitops.git"
            path.write_text(yaml.safe_dump({"schema_version": 2, "environments": {"workstation": env}}))
            value = args("status", "--config", str(path), "--env", "workstation", "--timeout", "20")
            self.assertEqual((value.cluster, value.repo_url, value.timeout), ("my-local", env["gitops"]["repository"], 20))


class ConnectionTests(unittest.TestCase):
    def test_merge_preserves_unrelated_data_and_adopts_identical_kind_entries(self):
        existing = kubeconfig("other")
        existing["preferences"] = {"colors": True}
        existing["extensions"] = [{"name": "other-tool", "extension": {"value": "retained"}}]
        incoming = kubeconfig()
        merged = connections.merge(existing, incoming, "startup-devops-baseline")
        self.assertEqual(merged["clusters"][0], existing["clusters"][0])
        self.assertEqual(merged["users"][0], existing["users"][0])
        self.assertEqual(merged["preferences"], existing["preferences"])
        self.assertEqual(merged["extensions"][0], existing["extensions"][0])
        self.assertEqual(merged["current-context"], incoming["current-context"])
        incoming["contexts"][0]["context"]["namespace"] = "my-namespace"
        adopted = connections.merge(incoming, kubeconfig(), "startup-devops-baseline")
        self.assertEqual(adopted["contexts"][0]["context"]["namespace"], "my-namespace")

    def test_owned_recreated_cluster_updates_but_foreign_collisions_fail(self):
        initial = connections.merge({}, kubeconfig(), "startup-devops-baseline")
        updated = connections.merge(initial, kubeconfig(server="https://127.0.0.1:54321"), "startup-devops-baseline")
        self.assertEqual(updated["clusters"][0]["cluster"]["server"], "https://127.0.0.1:54321")
        with self.assertRaises(configuration.OpsError):
            connections.merge(kubeconfig(server="https://foreign.invalid"), kubeconfig(), "startup-devops-baseline")
        initial["users"][0]["user"]["client-key-data"] = "manually-changed"
        with self.assertRaises(configuration.OpsError):
            connections.merge(initial, kubeconfig(), "startup-devops-baseline")

    def test_matching_names_and_certificates_do_not_adopt_extra_auth_or_proxy_settings(self):
        for section, field, extra in (("users", "user", {"exec": {"command": "unexpected-program", "apiVersion": "client.authentication.k8s.io/v1"}}),
                                      ("clusters", "cluster", {"proxy-url": "http://foreign.invalid"})):
            existing = kubeconfig()
            existing[section][0][field].update(extra)
            with self.subTest(section=section), self.assertRaises(configuration.OpsError):
                connections.merge(existing, kubeconfig(), "startup-devops-baseline")

    def test_connect_backup_permissions_and_conflict_does_not_modify_target(self):
        with tempfile.TemporaryDirectory() as directory, redirect_stdout(io.StringIO()):
            target = Path(directory) / "config"
            original = yaml.safe_dump(kubeconfig("other")).encode()
            target.write_bytes(original)
            connections.connect(kubeconfig(), "startup-devops-baseline", str(target))
            backups = list(target.parent.glob("config.backup-*"))
            self.assertEqual(len(backups), 1)
            self.assertEqual(backups[0].read_bytes(), original)
            for path in (target, backups[0]):
                self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
            foreign = yaml.safe_dump(kubeconfig(server="https://foreign.invalid"))
            target.write_text(foreign)
            with self.assertRaises(configuration.OpsError):
                connections.connect(kubeconfig(), "startup-devops-baseline", str(target))
            self.assertEqual(target.read_text(), foreign)

    def test_multiple_kubeconfigs_need_explicit_target(self):
        with patch.dict(os.environ, {"KUBECONFIG": "/a:/b"}):
            with self.assertRaises(configuration.OpsError):
                connections.target_path()
            self.assertEqual(connections.target_path("/chosen"), Path("/chosen"))

    def test_kind_output_cannot_introduce_other_named_entries(self):
        value = kubeconfig()
        value["contexts"].append(kubeconfig("foreign")["contexts"][0])
        with self.assertRaises(configuration.OpsError):
            connections.kind_config(yaml.safe_dump(value), "startup-devops-baseline")

    def test_persistent_debug_config_survives_failure_but_private_execution_config_is_removed(self):
        value = args()
        driver = local.Driver(value)
        commands = []
        def fake(command, **kwargs):
            commands.append(command)
            return subprocess.CompletedProcess(command, 0, yaml.safe_dump(kubeconfig()), "")
        with tempfile.TemporaryDirectory() as home, patch.object(Path, "home", return_value=Path(home)), patch.object(driver, "clusters", return_value=[value.cluster]), patch.object(local, "run", side_effect=fake), redirect_stdout(io.StringIO()):
            global_config = Path(home) / ".kube/config"
            global_config.parent.mkdir()
            global_config.write_text("user configuration remains unchanged")
            with self.assertRaisesRegex(RuntimeError, "fixture failure"):
                with driver.kubernetes():
                    private = Path(driver.kubeconfig)
                    driver.kube("get", "nodes")
                    raise RuntimeError("fixture failure")
            self.assertFalse(private.exists())
            self.assertIsNone(driver.kubeconfig)
            saved = connections.private_path(value.cluster)
            self.assertTrue(saved.exists())
            self.assertEqual(stat.S_IMODE(saved.stat().st_mode), 0o600)
            self.assertEqual(global_config.read_text(), "user configuration remains unchanged")
        self.assertEqual(commands[-1][:3], ["kubectl", "--kubeconfig", str(private)])
        self.assertIn("kind-" + value.cluster, commands[-1])

    def test_absent_cluster_never_uses_workstation_context(self):
        driver = local.Driver(args())
        with patch.object(driver, "clusters", return_value=[]), patch.object(local, "run") as run:
            with self.assertRaises(configuration.OpsError), driver.kubernetes():
                pass
            run.assert_not_called()

    def test_destroy_is_named_and_does_not_touch_shared_config(self):
        value = args("destroy", "--cluster", "test-local", "--confirm", "test-local")
        driver = local.Driver(value)
        with tempfile.TemporaryDirectory() as home, patch.object(Path, "home", return_value=Path(home)), patch.object(driver, "clusters", return_value=["test-local", "other"]), patch.object(local, "run") as run, redirect_stdout(io.StringIO()):
            shared = Path(home) / ".kube/config"
            shared.parent.mkdir()
            shared.write_text("unchanged")
            connections.atomic_write(connections.private_path("test-local"), "dedicated")
            driver.destroy()
            self.assertEqual(run.call_args.args[0], ["kind", "delete", "cluster", "--name", "test-local"])
            self.assertEqual(shared.read_text(), "unchanged")
            self.assertFalse(connections.private_path("test-local").exists())


class GitOpsTests(unittest.TestCase):
    def test_application_health_is_independent_of_workload_kind_and_endpoints(self):
        desired = application()
        local.application_ready(deepcopy(desired), desired)
        for mutation in ("revision", "source", "destination", "health", "sync", "error", "running"):
            actual = deepcopy(desired)
            if mutation == "revision": actual["status"]["sync"]["revision"] = "b" * 40
            elif mutation == "source": actual["spec"]["source"]["path"] = "wrong"
            elif mutation == "destination": actual["spec"]["destination"]["namespace"] = "wrong"
            elif mutation == "health": actual["status"]["health"]["status"] = "Progressing"
            elif mutation == "sync": actual["status"]["sync"]["status"] = "OutOfSync"
            elif mutation == "error": actual["status"]["conditions"] = [{"type": "ComparisonError"}]
            else: actual["status"]["operationState"] = {"phase": "Running"}
            with self.subTest(mutation=mutation), self.assertRaises(configuration.OpsError):
                local.application_ready(actual, desired)

    def test_tracking_requires_synced_commit_but_external_chart_keeps_its_version(self):
        desired = application()
        desired["spec"]["source"]["targetRevision"] = "main"
        local.application_ready(desired, desired, COMMIT)
        with self.assertRaisesRegex(configuration.OpsError, "observed"):
            local.application_ready(desired, desired, "b" * 40)
        chart = application("chart", "1.2.3")
        chart["spec"]["source"]["repoURL"] = "https://charts.example.invalid"
        driver = local.Driver(args("verify", "--revision", "main"))
        result = subprocess.CompletedProcess([], 0, json.dumps({"items": [desired, chart]}), "")
        with patch.object(driver, "kubernetes", return_value=nullcontext()), patch.object(driver, "kube", return_value=result), \
                patch.object(local, "check_remote") as check, redirect_stdout(io.StringIO()) as log:
            driver.verify(desired, [chart], COMMIT)
            check.assert_called_once_with(driver.args, COMMIT)
            self.assertIn("observed_revision=" + COMMIT, log.getvalue())

    def test_verify_uses_live_ref_or_asserts_sha_without_changing_tracking(self):
        for requested in (None, "feature/check", COMMIT):
            value = args()
            root = application("root")
            root["spec"]["source"]["targetRevision"] = "feature/check"
            with patch.object(local, "Driver") as driver, patch.object(local, "source", return_value=nullcontext((COMMIT, ROOT))), \
                    patch.object(cli, "children_for", return_value=[]), redirect_stdout(io.StringIO()):
                driver.deployed_root.return_value = root
                cli.verify_deployed(driver, value, requested)
                self.assertEqual(value.revision, requested or "feature/check")
                expected, _, commit = driver.verify.call_args.args
                self.assertEqual(expected["spec"]["source"]["targetRevision"], "feature/check")
                self.assertEqual(commit, COMMIT)
                driver.deploy.assert_not_called()
                with self.assertRaisesRegex(configuration.OpsError, "Deployed targetRevision"):
                    cli.verify_deployed(driver, value, "main")

    def test_invalid_live_ref_is_not_fetched(self):
        value = args()
        driver = local.Driver(value)
        root = application("root")
        root["spec"]["source"].update(repoURL=value.repo_url, targetRevision="--upload-pack=bad")
        with patch.object(driver, "kubernetes", return_value=nullcontext()), patch.object(driver, "root", return_value=root), \
                self.assertRaisesRegex(configuration.OpsError, "Invalid deployed"):
            driver.deployed_root()

    def test_real_git_tracking_tag_peeling_ref_collision_and_movement(self):
        with tempfile.TemporaryDirectory() as path, redirect_stdout(io.StringIO()):
            def git(*command):
                return subprocess.check_output(["git", "-c", "user.name=Test", "-c", "user.email=t@example.invalid",
                                                *command], cwd=path, text=True).strip()
            git("init", "-q", "-b", "main")
            git("commit", "--allow-empty", "-qm", "initial")
            first = git("rev-parse", "HEAD")
            git("tag", "-a", "v1.0.0", "-m", "first")
            git("switch", "-q", "-c", "feature/next")
            git("commit", "--allow-empty", "-qm", "next")
            second = git("rev-parse", "HEAD")
            value = args("deploy")
            value.repo_url = Path(path).as_uri()
            for ref, sha in (("main", first), ("v1.0.0", first), (first, first), ("HEAD", second), ("feature/next", second)):
                value.revision = ref
                with self.subTest(ref=ref), local.source(value) as (commit, _):
                    self.assertEqual(commit, sha)
                    local.check_remote(value, commit)
            git("commit", "--allow-empty", "-qm", "moved")
            with self.assertRaisesRegex(configuration.OpsError, "changed since"):
                local.check_remote(value, second)
            git("tag", "main")
            value.revision = "main"
            with self.assertRaisesRegex(configuration.OpsError, "Ambiguous"):
                local.check_remote(value, first)

    def test_verify_reads_only_nodes_argo_and_applications(self):
        driver = local.Driver(args("verify", "--revision", COMMIT))
        root = application("startup-devops-root")
        child = application()
        def kube(*command, **kwargs):
            if "applications.argoproj.io" in command:
                self.assertFalse(kwargs["trace"])
                return subprocess.CompletedProcess([], 0, json.dumps({"items": [root, child]}), "")
            return subprocess.CompletedProcess([], 0, "", "")
        with patch.object(driver, "kubernetes", return_value=nullcontext()), patch.object(driver, "kube", side_effect=kube) as read, redirect_stdout(io.StringIO()):
            driver.verify(root, [child], COMMIT)
        commands = [call.args for call in read.call_args_list]
        self.assertFalse(any("--raw" in command or "pods" in command or "demo-api" in command for command in commands))
        self.assertTrue(any("node" in command for command in commands))

    def test_verify_reports_changes_heartbeat_and_timeout_with_drift(self):
        driver = local.Driver(args("verify", "--timeout", "70", "--verbose", "--revision", COMMIT))
        root = application("startup-devops-root")
        child = application("monitoring")
        live = deepcopy(child)
        live["status"].update({
            "sync": {"status": "OutOfSync"}, "health": {"status": "Degraded"},
            "resources": [{"kind": "Deployment", "name": "grafana", "status": "OutOfSync"}],
            "operationState": {"phase": "Failed", "syncResult": {"resources": [
                {"message": "0/1 nodes are available: 1 Insufficient cpu."}]}}})
        def kube(*command, **kwargs):
            if "applications.argoproj.io" in command:
                self.assertTrue(kwargs["trace"])
                if clock[0] >= 5:
                    live["status"]["health"]["status"] = "Healthy"
                return subprocess.CompletedProcess([], 0, json.dumps({"items": [root, live]}), "")
        clock = [0]
        def sleep(seconds):
            clock[0] += seconds
        with patch.object(driver, "kubernetes", return_value=nullcontext()), patch.object(driver, "kube", side_effect=kube), patch.object(local.time, "monotonic", side_effect=lambda: clock[0]), patch.object(local.time, "sleep", side_effect=sleep), redirect_stdout(io.StringIO()) as log:
            with self.assertRaisesRegex(configuration.OpsError, "timed out.*monitoring.*drift=Deployment/grafana"):
                driver.verify(root, [child], COMMIT)
        self.assertEqual(log.getvalue().count("[wait]"), 3)
        self.assertIn("health=Healthy", log.getvalue())
        self.assertIn("lastSyncReason=InsufficientCPU", log.getvalue())

    def test_verify_existing_deployment_ignores_configured_floating_revision_and_preserves_helm_inputs(self):
        root = application("startup-devops-root")
        root["spec"]["source"]["helm"] = {"parameters": [{"name": "an.existing.setting", "value": "preserved"}]}
        with patch.object(cli.shutil, "which", return_value="/fixture/tool"), patch.object(local, "Driver") as driver_class, patch.object(local, "source", return_value=nullcontext((COMMIT, ROOT))) as source, patch.object(local, "root_application", return_value=deepcopy(root)), patch.object(cli, "children_for", return_value=[application()]):
            driver = driver_class.return_value
            driver.deployed_root.return_value = root
            self.assertEqual(cli.main(["--config", str(EXAMPLE_CONFIG), "verify"]), 0)
            self.assertEqual(source.call_args.args[0].revision, COMMIT)
            self.assertEqual(driver.verify.call_args.args[0]["spec"]["source"]["helm"], root["spec"]["source"]["helm"])
            driver.deploy.assert_not_called()
            driver.create.assert_not_called()

    def test_deploy_prints_verify_for_selected_target_after_apply(self):
        root = application("example-root")
        with tempfile.TemporaryDirectory() as directory:
            inventory = Path(directory) / "my inventory.yaml"
            inventory.write_bytes(EXAMPLE_CONFIG.read_bytes())
            for overrides in ([], ["--cluster", "another-kind", "--repo-url", "https://example.org/me/fork.git",
                                   "--timeout", "120"]):
                with self.subTest(overrides=overrides), patch.object(cli, "require_tools"), patch.object(
                    cli, "deployment_inputs", return_value=(COMMIT, root, [])
                ), patch.object(local, "Driver") as driver, redirect_stdout(io.StringIO()) as output:
                    self.assertEqual(cli.main(["deploy", "--config", str(inventory), "--revision", "main", *overrides]), 0)
                    driver.return_value.deploy.assert_called_once_with(root, [])
                    driver.return_value.verify.assert_not_called()
                    lines = output.getvalue().splitlines()
                    self.assertIn("Applied Application argocd/example-root with targetRevision=main", lines[-3])
                    self.assertIn("wait for readiness", lines[-2])
                    self.assertTrue(lines[-1].startswith("[next] "))
                    self.assertEqual(shlex.split(lines[-1][7:]),
                                     configuration.cli_hint("verify", "local", inventory) + ["--revision", "main"] + overrides)

    def test_source_preflight_failure_does_not_create_cluster(self):
        with patch.object(cli.shutil, "which", return_value="/fixture/tool"), patch.object(local, "source", side_effect=configuration.OpsError("missing source")), patch.object(local, "Driver") as driver, redirect_stderr(io.StringIO()):
            self.assertEqual(cli.main(["--config", str(EXAMPLE_CONFIG), "up", "--revision", "main"]), 1)
            driver.return_value.create.assert_not_called()

    @patch.object(local, "check_remote")
    def test_up_only_bootstraps_and_hands_off_to_gitops(self, check_remote):
        root = application("startup-devops-root")
        with patch.object(cli.shutil, "which", return_value="/fixture/tool"), patch.object(local, "source", return_value=nullcontext((COMMIT, ROOT))), patch.object(local, "root_application", return_value=root), patch.object(cli, "children_for", return_value=[application()]), patch.object(local, "Driver") as driver_class, redirect_stdout(io.StringIO()):
            self.assertEqual(cli.main(["--config", str(EXAMPLE_CONFIG), "up", "--revision", "main"]), 0)
            calls = [call[0] for call in driver_class.return_value.method_calls]
            self.assertEqual(calls, ["create", "install", "deploy", "verify"])
            self.assertEqual(check_remote.call_count, 2)
            self.assertEqual(driver_class.return_value.verify.call_args.args[-1], COMMIT)

    @unittest.skipUnless(shutil.which("helm"), "Helm required for real render")
    def test_root_and_same_repo_children_preserve_requested_ref(self):
        for ref in ("main", "HEAD", "feature/one", "v1.2.3", COMMIT):
            with self.subTest(ref=ref):
                value = args("deploy", "--revision", ref)
                root = local.root_application(value, value.revision, ROOT)
                self.assertEqual(root["spec"]["source"]["targetRevision"], ref)
                children = cli.children_for(root, ROOT, value)
                local_sources = [app["spec"]["source"] for app in children
                                 if app["spec"]["source"]["repoURL"] == value.repo_url]
                self.assertTrue(local_sources)
                self.assertEqual({s["targetRevision"] for s in local_sources}, {ref})
                self.assertTrue(any(app["spec"]["source"]["targetRevision"] != ref for app in children))

    @unittest.skipUnless(shutil.which("helm"), "Helm required for real render")
    def test_monitoring_requests_bootstrap_credentials(self):
        value = args("deploy", "--revision", "main")
        root = local.root_application(value, value.revision, ROOT)
        children = cli.children_for(root, ROOT, value)
        child = next(child for child in children if child["metadata"]["name"] == "monitoring")
        grafana = child["spec"]["source"]["helm"]["valuesObject"]["grafana"]
        self.assertEqual(grafana["admin"], {"existingSecret": "observability-grafana-admin",
                                           "userKey": "admin-user", "passwordKey": "admin-password"})
        with patch.object(local.local_grafana, "ensure_secret") as ensure:
            local.local_grafana.prepare(None, children)
            ensure.assert_called_once_with(None, "observability")
            del grafana["admin"]
            local.local_grafana.prepare(None, children)
            self.assertEqual(ensure.call_count, 1)

    @unittest.skipUnless(shutil.which("helm"), "Helm required for real render")
    def test_previous_demo_root_inputs_remain_renderable_for_readonly_verification(self):
        from tests.ops import test_demo_api
        # unittest discover can import the same test package as ops instead.
        demo = test_demo_api.local
        old_root = demo.root_application(demo.parser().parse_args(["deploy", "--revision", "main"]), COMMIT)
        value = args()
        children = cli.children_for(old_root, ROOT, value)
        child = next(child for child in children if child["metadata"]["name"] == "demo-api")
        params = {item["name"]: item["value"] for item in child["spec"]["source"]["helm"]["parameters"]}
        self.assertEqual(params["image.tag"], "local-" + COMMIT[:12])
        self.assertEqual(params["delivery.sourceCommit"], COMMIT)

    @unittest.skipUnless(shutil.which("helm"), "Helm required for real render")
    def test_custom_application_without_demo_or_http_contract_renders_and_fetches(self):
        with tempfile.TemporaryDirectory() as directory:
            repo = Path(directory)
            chart = repo / "gitops"
            (chart / "templates").mkdir(parents=True)
            (chart / "Chart.yaml").write_text("apiVersion: v2\nname: fixture\nversion: 0.1.0\n")
            (chart / "templates/custom.yaml").write_text(yaml.safe_dump(application()))
            root = application("startup-devops-root")
            root["spec"]["source"]["path"] = "gitops"
            (repo / "root.yaml").write_text(yaml.safe_dump(root))
            subprocess.run(["git", "init", "-q", str(repo)], check=True)
            subprocess.run(["git", "add", "."], cwd=repo, check=True)
            subprocess.run(["git", "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", "commit", "-qm", "custom GitOps only"], cwd=repo, check=True)
            expected = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()
            value = args("deploy", "--revision", "HEAD")
            value.repo_url = str(repo)  # Local Git fixture, not a supported CLI URL.
            value.root_manifest = "root.yaml"
            value.parameters = {}
            with local.source(value) as (commit, checkout):
                self.assertEqual(commit, expected)
                fetched = local.root_application(value, value.revision, checkout)
                children = local.render_children(fetched, checkout)
                self.assertEqual([child["metadata"]["name"] for child in children], ["custom-workload"])
                self.assertFalse((checkout / "apps/demo-api").exists())

            entry = configuration.environment(EXAMPLE_CONFIG, "local")
            entry["gitops"].update(revision="missing", parameters={})
            entry["delivery_environment"] = "custom-apps"
            catalog = repo / "catalog.json"
            catalog.write_text(json.dumps({"environments": {"custom-apps": {"root_manifest": "root.yaml"}}}))
            # Use a supported HTTPS inventory URL and route only this Git fixture to disk.
            url = "https://example.invalid/team/preflight.git"
            entry["gitops"]["repository"] = url
            inventory = repo / "inventory.yaml"
            inventory.write_text(yaml.safe_dump({"schema_version": 2, "environments": {"workstation": entry}}))
            command = ["preflight", "--env", "workstation", "--config", str(inventory), "--check-inputs"]
            git_config = {"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": f"url.{repo.as_uri()}.insteadOf",
                          "GIT_CONFIG_VALUE_0": url}
            with patch.dict(os.environ, git_config), patch.object(configuration, "DELIVERY_CONFIG", catalog), \
                    patch.object(local, "Driver") as driver, patch.object(cli, "require_tools"):
                with redirect_stdout(io.StringIO()) as output, redirect_stderr(io.StringIO()):
                    self.assertEqual(cli.main(command + ["--revision", "HEAD"]), 0)
                    report = json.loads(output.getvalue())
                    self.assertTrue(report["inputs_checked"])
                    self.assertEqual(report["environment"], "workstation")
                    self.assertEqual(report["delivery_environment"], "custom-apps")
                    self.assertEqual(report["gitops_root"], "root.yaml")
                    self.assertEqual(report["requested_revision"], "HEAD")
                    self.assertEqual(report["resolved_revision"], expected)
                    self.assertEqual(report["child_applications"], ["custom-workload"])
                with redirect_stderr(io.StringIO()):
                    self.assertEqual(cli.main(command), 1)
                driver.assert_not_called()


if __name__ == "__main__":
    unittest.main()
