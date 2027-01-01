"""Build small, independent, local Git histories. Nothing here ships in the wheel."""
import json
from pathlib import Path
import shutil
import subprocess
import sys

ASSETS = Path(__file__).resolve().parent / "fixtures"
REQUESTS = json.loads((ASSETS / "requests.json").read_bytes())
BLUE, GREEN = "orders-dev-blue", "orders-dev-green"
APP, BUILD = "orders-api", "220.1/orders-api"
IMAGE = "registry.example.invalid/team/" + APP
OLD, NEW = ("sha256:" + c * 64 for c in "ab")
CLUSTER = "lab-dev"
LOCAL, PLAIN, HTTP = ("clusters/" + p for p in ("local/platform", "aws/overlays/dev",
                                                 "aws/profiles/dev-alb-http"))


def put(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text((data if isinstance(data, str) else json.dumps(data, indent=2)) + "\n",
                    encoding="utf-8")


def git(repo, *args):
    return subprocess.check_output(["git", "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                                    "-c", "commit.gpgsign=false", "-c", "core.hooksPath=/dev/null",
                                    *args], cwd=repo, text=True).strip()


def commit(repo, message="fixture"):
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", message)
    return git(repo, "rev-parse", "HEAD")


def snapshot(repo, branch="main"):
    git(repo, "init", "-q", "-b", branch)
    return dict(name=repo.name, path=str(repo.resolve()), ref=branch, commit=commit(repo))


def kustomization(**fields):
    return dict(apiVersion="kustomize.config.k8s.io/v1beta1", kind="Kustomization", **fields)


def make_dev(directory, *, app=APP, build=BUILD, prefix="delivery/workloads", namespace="shop-dev"):
    platform, code, target, control = (directory / d for d in
        ("platform", "services", "delivery-nonprod", "workloads-control"))
    put(platform / "bootstrap/scopes.json", {"clusters": [CLUSTER]})
    put(code / "delivery.json", {"app_id": app})
    state = {}
    registry = "registry.example.invalid/team/" + app
    for instance, engine, color in [(BLUE, "helm", "blue"), (GREEN, "kustomize", "green")]:
        ns = namespace + "-" + color
        path = f"{prefix}/{engine}/{app}/{instance}"
        put(control / "clusters" / CLUSTER / "workloads" / (instance + ".yaml"),
            dict(app=app, instance=instance, namespace=ns, path=path, targetRevision="dev"))
        base = target / path
        if engine == "helm":
            shutil.copytree(ASSETS / "chart", base / "chart")
            templates = base / "chart/templates"
            work = (templates / "workload.yaml").read_text().split("---")[0]
            put(templates / "worker.yaml", work.replace("{{ .Release.Name }}", "{{ .Release.Name }}-worker")
                .replace("name: main", "name: consumer").replace("{{ .Values.replicas }}", "1"))
            put(base / "values/target.yaml", {"replicas": 2})
            put(base / "values/release.yaml", {"image": {"repository": registry, "digest": OLD}})
            bindings = [[BLUE, "main"], [BLUE + "-worker", "consumer"]]
        else:
            base.mkdir(parents=True)
            shutil.copy(ASSETS / "workload.yaml", base)
            put(base / "kustomization.yaml", kustomization(
                namespace=ns, resources=["workload.yaml"], namePrefix=instance + "-",
                images=[dict(name="placeholder.invalid/http", newName=registry, digest=OLD)]))
            bindings = [[GREEN + "-http", "main"]]
        state[instance] = dict(cluster=CLUSTER, namespace=ns, app=app, path=path, occupied=False,
                               image_bindings=bindings, capacity_targets=[bindings[0][0]],
                               minimum=1, maximum=6, hpa=False)

    repos = dict(installation=snapshot(platform), source=snapshot(code),
                 target=snapshot(target, "dev"), control=snapshot(control),
                 release={"path": str(directory / "must-not-read")})
    for item in state.values():
        item["synced_commit"] = repos["target"]["commit"]
    asset = dict(verified=True, repository=code.name, build_id=build, app_id=app,
                 source_commit=repos["source"]["commit"], image=registry + "@" + NEW)
    policy = dict(principal="operator", revision="v1", stage="dev", dev_branch="dev",
                  instances=[BLUE, GREEN], actions=["deliver", "scale"], required_reviews=0)
    return dict(layout="dev", repos=repos, state=state, policy=policy,
                tool_revision="test-v1", builds={build: asset})


def target_path(context, instance=BLUE):
    return Path(context["repos"]["target"]["path"]) / context["state"][instance]["path"]


def repin(context, role="target"):
    spec = context["repos"][role]
    spec["commit"] = commit(spec["path"], "change fixture")
    if role == "target":
        for item in context.get("state", {}).values():
            item["synced_commit"] = spec["commit"]


def proposal(context, *, extra=None, change_image=True):
    spec = context["repos"]["target"]
    repo = Path(spec["path"])
    git(repo, "switch", "-q", "--detach", spec["commit"])
    release = target_path(context) / "values/release.yaml"
    if change_image:
        put(release, {"image": {"repository": IMAGE, "digest": NEW}})
    if extra:
        extra(repo, release)
    context["candidate_commit"] = commit(repo, "proposed change") if extra or change_image else spec["commit"]
    git(repo, "switch", "-q", spec["ref"])


def make_legacy(directory):
    repo = directory / "legacy"
    chart = "apps/demo-api/helm"
    shutil.copytree(ASSETS / "chart", repo / chart)
    put(repo / chart / "values.yaml", {"image": {"repository": IMAGE, "digest": OLD}, "replicas": 2})
    echo = repo / "apps/echo-api/kustomize"
    put(echo.parent / "delivery.json", {"deployments": {"aws-dev": "kustomize"}})
    put(echo / "kustomization.yaml", kustomization(resources=["workload.yaml"], namePrefix="echo-"))
    shutil.copy(ASSETS / "workload.yaml", echo)
    put(repo / "delivery/standard/config.json",
        dict(application=dict(chart=chart, release_name="demo-api"), promotion=dict(dev="aws-dev"),
             environments={"local": dict(root_manifest=LOCAL + "/root.yaml", cluster_paths=[]),
                           "aws-dev": dict(root_manifest=PLAIN + "/root.yaml",
                                           personal_http_root=HTTP + "/root.yaml", cluster_paths=[])}))
    for root in (LOCAL, PLAIN, HTTP):
        def application(name, path, ns, **options):
            source = dict(path=path, repoURL="https://example.invalid/local", targetRevision="main", **options)
            put(repo / root / (name + ".yaml"), dict(apiVersion="argoproj.io/v1alpha1", kind="Application",
                metadata=dict(name=name), spec=dict(source=source, destination=dict(namespace=ns))))

        application("root", root, "argocd")
        application("demo", chart, "apps", helm={"releaseName": "demo-api"})
        resources = ["demo.yaml"]
        if root != PLAIN:
            application("echo", "apps/echo-api/kustomize", "apps")
            resources.append("echo.yaml")
        put(repo / root / "kustomization.yaml", kustomization(resources=resources))
    return dict(layout="legacy", repos={"target": snapshot(repo)},
                legacy={"instances": {"demo-api-dev": "demo-api", "echo-api-dev": "echo-api"}})


if __name__ == "__main__":
    directory = Path(sys.argv[1]).resolve()
    directory.mkdir()
    put(directory / "context.json", make_dev(directory))
    put(directory / "request.json", REQUESTS["D01"])
