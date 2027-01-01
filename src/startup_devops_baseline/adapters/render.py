"""Small local subset of Helm and Kustomize. Never enable remote dependencies."""
import re
import tempfile
from pathlib import Path

import yaml

from ..contracts.io import Invalid, unique
from ..core.result import Stop, require
from .git_read import label, relative
from .process import run


class Loader(yaml.SafeLoader):
    def compose_node(self, parent, index):
        if self.check_event(yaml.AliasEvent):
            raise Invalid()
        return super().compose_node(parent, index)

    def construct_mapping(self, node, deep=False):
        return unique(self.construct_pairs(node, deep=deep))


# YAML 1.1 would silently turn names like "on" into boolean keys.
Loader.yaml_implicit_resolvers = {
    k: [item for item in v if item[0] not in ("tag:yaml.org,2002:bool", "tag:yaml.org,2002:timestamp")]
    for k, v in yaml.SafeLoader.yaml_implicit_resolvers.items()
}
Loader.add_implicit_resolver("tag:yaml.org,2002:bool", re.compile("^(true|false)$", re.I), list("tTfF"))


def documents(raw):
    try:
        result = [o for o in yaml.load_all(raw, Loader=Loader) if o is not None]
        require(result and all(isinstance(o, dict) for o in result), "render_unresolved")
        return result
    except (yaml.YAMLError, Invalid, RecursionError, ValueError) as exc:
        raise Stop("render_unresolved") from exc


def mapping(path):
    require(path.is_file(), "render_unresolved")
    values = documents(path.read_bytes())
    require(len(values) == 1, "render_unresolved")
    return values[0]


def _local(base, path, root):
    require(isinstance(path, str) and re.fullmatch(r"[\w./-]+", path)
            and not path.startswith("/") and "//" not in path
            and ".git" not in path.lower() and "github.com" not in path.lower(), "unsafe_path")
    result = (base / path).resolve()
    require(result.is_relative_to(root) and result.exists(), "unsafe_path")
    return result


def _check_kustomization(root, base, visited):
    if base in visited:
        return
    visited.add(base)
    files = [base / name for name in ("kustomization.yaml", "kustomization.yml", "Kustomization")
             if (base / name).is_file()]
    require(len(files) == 1, "render_unresolved")
    spec = mapping(files[0])
    require(set(spec) <= {"apiVersion", "kind", "resources", "namePrefix", "nameSuffix",
                          "namespace", "labels", "images", "patches", "commonLabels",
                          "commonAnnotations", "replicas"}, "unsupported_dependency")
    for resource in spec["resources"]:
        path = _local(base, resource, root)
        if path.is_dir():
            _check_kustomization(root, path, visited)
        else:
            documents(path.read_bytes())
    for patch in spec.get("patches", []):
        require(isinstance(patch, dict) and set(patch) <= {"target", "path", "patch", "options"},
                "unsupported_dependency")
        if "path" in patch:
            require(_local(base, patch["path"], root).is_file(), "unsafe_path")


def render(root, path, namespace, helm=None):
    base = root / relative(path)
    require(base.is_dir(), "render_unresolved")
    if helm is None:
        _check_kustomization(root, base, set())
        return documents(run("kubectl", ["kustomize", "."], cwd=base, failure="render_unresolved"))
    require(set(helm) <= {"valueFiles", "values", "valuesObject", "parameters", "releaseName"},
            "unsupported_dependency")
    require(not mapping(base / "Chart.yaml").get("dependencies")
            and not (base / "requirements.yaml").exists() and not (base / "charts").exists(),
            "unsupported_dependency")
    args = ["template", label(helm.get("releaseName", "local-root")), ".", "-n", label(namespace)]
    with tempfile.TemporaryDirectory() as temp:
        for item in helm.get("valueFiles", []):
            value = _local(base, item, root)
            mapping(value)
            args.extend(["--values", str(value)])
        if "valuesObject" in helm or "values" in helm:
            overlay = Path(temp) / "overrides.yaml"
            overlay.write_text(yaml.safe_dump(helm["valuesObject"]) if "valuesObject" in helm
                               else helm["values"], encoding="utf8")
            mapping(overlay)
            args.extend(["--values", str(overlay)])
        for param in helm.get("parameters", []):
            args.extend(["--set-string" if param.get("forceString") else "--set",
                         label(param["name"]) + "=" + param["value"]])
        return documents(run("helm", args, cwd=base, failure="render_unresolved"))


def versions(root, engines):
    results = {}
    if "helm" in engines:
        results["helm"] = run("helm", ["version", "--short"], cwd=root, failure="tool_unavailable").decode().strip()
    if "kustomize" in engines:
        results["kubectl"] = run("kubectl", ["version", "--client"], cwd=root, failure="tool_unavailable").decode().strip()
    return results
