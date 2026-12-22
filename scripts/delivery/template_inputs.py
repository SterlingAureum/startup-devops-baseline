"""Resolve the static, local dependency subset for published template source trees."""
import posixpath
import re

import yaml

from common import DIGEST, UniqueLoader


class Invalid(ValueError):
    """A stable diagnostic code. Never include parser output or source contents."""


def manifest(files, name):
    if name not in files:
        raise Invalid("missing_manifest")
    try:
        value = yaml.load(files[name][1], Loader=UniqueLoader)
    except (yaml.YAMLError, TypeError, ValueError, OverflowError) as exc:
        raise Invalid("invalid_manifest") from exc
    if not isinstance(value, dict):
        raise Invalid("invalid_manifest")
    return value


def items(doc, field):
    value = doc.get(field, [])
    if not isinstance(value, list):
        raise Invalid("invalid_dependency_list")
    return value


def resolve(folder, ref):
    if (not isinstance(ref, str) or not re.fullmatch(r"[A-Za-z0-9_./-]+", ref)
            or ref.startswith("/") or "//" in ref):
        raise Invalid("nonlocal_reference")
    path = posixpath.normpath(posixpath.join(folder, ref))
    if path == ".." or path.startswith("../"):
        raise Invalid("reference_outside_repository")
    return path


def chart_dependencies(asset, files, assets):
    chart = manifest(files, "Chart.yaml")
    name, version = asset.split("/")[-2:]
    if (chart.get("apiVersion") != "v2" or chart.get("name") != name or chart.get("version") != version):
        raise Invalid("chart_identity_mismatch")
    if any(p.startswith("charts/") or p in ("requirements.yaml", "requirements.lock") for p in files):
        raise Invalid("unsupported_chart_dependency")
    dependencies = items(chart, "dependencies")
    if not dependencies:
        if "Chart.lock" in files:
            raise Invalid("unexpected_chart_lock")
        return []
    lock = manifest(files, "Chart.lock")
    locked = items(lock, "dependencies")
    if not DIGEST.fullmatch(str(lock.get("digest", ""))) or len(locked) != len(dependencies):
        raise Invalid("chart_lock_mismatch")
    edges = []
    for dep, pin in zip(dependencies, locked):
        if not isinstance(dep, dict) or not isinstance(pin, dict):
            raise Invalid("invalid_chart_dependency")
        repo = dep.get("repository")
        if not isinstance(repo, str) or not repo.startswith("file://"):
            raise Invalid("nonlocal_chart")
        target = resolve(asset, repo.removeprefix("file://"))
        if target not in assets or not target.startswith("templates/helm/"):
            raise Invalid("unknown_chart")
        if target.split("/")[-2:] != [dep.get("name"), dep.get("version")]:
            raise Invalid("chart_version_mismatch")
        if any(dep[k] != pin.get(k) for k in ("name", "version", "repository")):
            raise Invalid("chart_lock_mismatch")
        edges.append(("chart", target))
    return edges


KUSTOMIZATIONS = ("kustomization.yaml", "kustomization.yml", "Kustomization")
# Admit only fields whose file inputs can be enumerated without running plugins.
STATIC_FIELDS = {
    "apiVersion", "kind", "metadata", "namespace", "namePrefix", "nameSuffix", "commonLabels",
    "commonAnnotations", "labels", "images", "replicas", "generatorOptions", "buildMetadata",
    "resources", "bases", "components", "patches", "configMapGenerator", "secretGenerator",
}


def kustomize_dependencies(asset, files, assets):
    edges = []
    active = set()

    def local_file(folder, ref):
        path = resolve(folder, ref)
        if not path.startswith(asset + "/") or path[len(asset) + 1:] not in files:
            raise Invalid("missing_or_external_file")

    def visit(folder, component):
        if folder in active:
            raise Invalid("dependency_cycle")
        active.add(folder)
        prefix = folder[len(asset) + 1:]
        manifests = [posixpath.join(prefix, name) for name in KUSTOMIZATIONS]
        matches = [path for path in manifests if path in files]
        if len(matches) != 1:
            raise Invalid("expected_one_kustomization")
        doc = manifest(files, matches[0])
        if set(doc) - STATIC_FIELDS:
            raise Invalid("unsupported_kustomize_field")
        expected_kind = "Component" if component else "Kustomization"
        if doc.get("kind", "Kustomization") != expected_kind:
            raise Invalid("kustomize_kind_mismatch")
        for field in ("resources", "bases", "components"):
            for ref in items(doc, field):
                target = resolve(folder, ref)
                is_component = field == "components"
                if target == asset or target.startswith(asset + "/"):
                    if not is_component and target[len(asset) + 1:] in files:
                        continue
                    visit(target, is_component)
                else:
                    required = "components/kustomize/" if is_component else "templates/kustomize/"
                    if target not in assets or not target.startswith(required):
                        raise Invalid("unknown_versioned_dependency")
                    edges.append(("component" if is_component else "base", target))
        for patch in items(doc, "patches"):
            if not isinstance(patch, dict) or ("path" in patch) == ("patch" in patch):
                raise Invalid("invalid_patch")
            if "path" in patch:
                local_file(folder, patch["path"])
        for field in ("configMapGenerator", "secretGenerator"):
            for generator in items(doc, field):
                if not isinstance(generator, dict) or set(generator) - {
                    "name", "namespace", "behavior", "type", "options", "literals", "files", "envs", "env"
                }:
                    raise Invalid("unsupported_generator")
                for ref in items(generator, "files"):
                    if not isinstance(ref, str):
                        raise Invalid("invalid_generator_file")
                    local_file(folder, ref.partition("=")[2] if "=" in ref else ref)
                for ref in items(generator, "envs"):
                    local_file(folder, ref)
                if "env" in generator:
                    local_file(folder, generator["env"])
        active.remove(folder)

    visit(asset, asset.startswith("components/"))
    return edges


def dependencies(asset, assets):
    if asset.startswith("templates/helm/"):
        return chart_dependencies(asset, assets[asset], assets)
    return kustomize_dependencies(asset, assets[asset], assets)
