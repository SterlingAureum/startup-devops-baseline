"""Discover legacy Root consumers and the minimal multi-repository dev layout."""

from ..contracts.io import read_object
from ..core.result import Stop, reject_if, require
from ..core.targets import Entry, check_owners, index
from .git_read import checkout, label, reference, relative
from .render import mapping, render


def _apps(tree, cfg):
    standard = cfg["application"]
    apps = {relative(standard["chart"]): label(standard["release_name"])}
    other = dict(cfg.get("additional_apps", {}))
    for file in sorted(tree.glob("apps/*/delivery.json")):
        name = label(file.parent.name)
        reject_if(name in other, "ambiguous_registration")
        other[name] = read_object(file)
    for name, registration in other.items():
        for engine in registration["deployments"].values():
            require(engine in ("helm", "kustomize"), "layout_unresolved")
            path = f"apps/{label(name)}/{engine}"
            reject_if(path in apps and apps[path] != name, "ambiguous_registration")
            apps[path] = name
    return apps


def _roots(tree, cfg):
    for environment, info in sorted(cfg["environments"].items()):
        paths = [info["root_manifest"], *info.get("database_profiles", {}).values()]
        if "personal_http_root" in info:
            paths.append(info["personal_http_root"])
        for path in paths:
            manifest = mapping(tree / relative(path))
            yield label(environment), manifest["spec"]
        for path in info["cluster_paths"]:
            if path.rstrip("/").endswith("-prepare-database"):
                spec = mapping(tree / relative(info["root_manifest"]))["spec"]
                spec["source"]["path"] = path.rstrip("/")
                yield label(environment), spec


def _render_spec(tree, spec):
    source = spec["source"]
    require(set(source) <= {"repoURL", "targetRevision", "path", "helm"}
            and "sources" not in spec, "unsupported_dependency")
    return render(tree, source["path"], spec["destination"]["namespace"], source.get("helm"))


def legacy_inventory(tree, app=None, *, dev_only=False):
    cfg = read_object(tree / "delivery/standard/config.json")
    registrations = _apps(tree, cfg)
    found, excluded, missing = [], set(), set()
    for environment, spec in _roots(tree, cfg):
        if dev_only and environment not in (cfg["promotion"]["dev"], "local"):
            continue
        source = spec["source"]
        path = relative(source["path"])
        try:
            entries = []
            for obj in _render_spec(tree, spec):
                if obj["kind"] != "Application":
                    continue
                child = obj["spec"]
                require("sources" not in child, "unsupported_dependency")
                repo = child["source"]
                location = repo.get("path")
                name = registrations.get(location)
                if name is None:
                    require(not (location or "").startswith("apps/"), "registration_unresolved")
                    continue
                require(repo["repoURL"] == source["repoURL"], "snapshot_unavailable")
                ref = reference(repo["targetRevision"])
                require(ref == source["targetRevision"], "snapshot_unavailable")
                entry = Entry(label(obj["metadata"]["name"]), name, environment,
                              label(child["destination"]["namespace"]), path, location, ref,
                              "helm" if "helm" in repo else "kustomize")
                objects = index(entry, _render_spec(tree, child), legacy=True)
                if not app or name == app:
                    entries.append((entry, objects))
            if not entries:
                excluded.add(path)
            found.extend(entries)
        except Stop as exc:
            missing.add(exc.reason)
    return found, sorted(excluded), sorted(missing)


def legacy_limits(context, request, snapshot, notes, records):
    """Known legacy conflicts can be established before build provenance."""
    info = context.get("legacy", {})
    app = info.get("instances", {}).get(request["instance_id"])
    if not app:
        raise Stop("installation_unconfirmed")
    found, excluded, missing = legacy_inventory(snapshot.root, label(app), dev_only=True)
    for entry, _ in found:
        notes.append(f"Candidate   {entry.root}  {entry.path} @ {entry.ref}")
    notes.extend("Excluded    " + name + " (no binding)" for name in excluded)
    if missing:
        raise Stop(missing[0])
    installed = info.get("installed")
    require(isinstance(installed, list), "installation_unconfirmed")
    known = set(excluded) | {entry.root for entry, _ in found}
    groups, affected = [], set()
    for number, selection in enumerate(installed):
        require(type(selection.get("tracks")) is bool, "installation_unconfirmed")
        selected, roots = found, known
        if selection.get("commit") != snapshot.commit:
            require(not selection["tracks"] and selection.get("commit"), "snapshot_unavailable")
            spec = dict(context["repos"]["target"], ref=selection["commit"], commit=selection["commit"])
            spec.pop("tree", None)
            fixed = checkout(f"fixed-{number}", spec, snapshot.root.parent, legacy=True)
            records.append(fixed.record())
            selected, absent, gaps = legacy_inventory(fixed.root, app, dev_only=True)
            require(not gaps, "snapshot_unavailable")
            roots = set(absent) | {entry.root for entry, _ in selected}
        require(selection["root"] in roots, "installation_unconfirmed")
        for entry, objects in selected:
            if entry.root != selection["root"]:
                continue
            cluster = label(selection["cluster"])
            groups.append({(cluster, *key[1:]) for key in objects})
            if selection["tracks"]:
                affected.add(label(selection["instance"]))
            else:
                notes.append("Fixed       " + entry.root)
    check_owners(groups)
    reject_if(request["instance_id"] not in affected, "instance_not_attached")
    reject_if(len(affected) > 1, "scope_exceeded")
    # The initial legacy adapter has no authenticated writer or build lookup.
    raise Stop("source_not_proven" if request["action"] == "deliver" else "policy_unconfirmed")


def dev_entries(snapshots):
    tree = snapshots["control"].root
    scopes = read_object(snapshots["installation"].root / "bootstrap/scopes.json")
    clusters = {label(value) for value in scopes["clusters"]}
    entries = {}
    require(clusters, "installation_unconfirmed")
    for cluster in sorted(clusters):
        directory = tree / "clusters" / cluster / "workloads"
        require(directory.is_dir(), "installation_unconfirmed")
        for path in sorted(directory.iterdir()):
            require(path.is_file() and path.suffix in {".yaml", ".yml"}, "layout_unresolved")
            item = mapping(path)
            require(set(item) == {"app", "instance", "namespace", "path", "targetRevision"},
                    "layout_unresolved")
            instance = label(item["instance"])
            reject_if(instance in entries, "multiple_owners")
            require(instance == path.stem, "layout_unresolved")
            ref = reference(item["targetRevision"])
            require(ref == snapshots["target"].ref, "snapshot_unavailable")
            location = relative(item["path"])
            folder = snapshots["target"].root / location
            helm = (folder / "chart/Chart.yaml").is_file()
            require(helm != (folder / "kustomization.yaml").is_file(), "layout_unresolved")
            entries[instance] = Entry(instance, label(item["app"]), cluster,
                                      label(item["namespace"]), path.relative_to(tree).as_posix(),
                                      location, ref, "helm" if helm else "kustomize")
    require(entries, "installation_unconfirmed")
    return entries


def render_dev(root, entries):
    by_instance = {}
    for instance, entry in entries.items():
        path, options = entry.path, None
        if entry.engine == "helm":
            path += "/chart"
            options = {"releaseName": instance,
                       "valueFiles": ["../values/target.yaml", "../values/release.yaml"]}
        objects = render(root, path, entry.namespace, options)
        by_instance[instance] = index(entry, objects)
    check_owners(by_instance.values())
    return by_instance
