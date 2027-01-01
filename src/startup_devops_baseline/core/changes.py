"""Compare full inputs and rendered resources. Only bound fields may differ."""
from copy import deepcopy
from dataclasses import dataclass

from ..contracts.io import canonical
from .decision import IMAGE
from .result import Stop, reject_if, require


@dataclass(frozen=True)
class Edit:
    path: str
    keys: tuple
    value: str | int

    def apply(self, document):
        result = deepcopy(document)
        cursor = result
        for key in self.keys[:-1]:
            cursor = cursor[key]
        require(self.keys[-1] in cursor, "binding_unconfirmed")
        cursor[self.keys[-1]] = self.value
        return result


def edit_for(entry, value, state, source):
    """First release conventions, one image digest or one capacity field."""
    capacity = type(value) is int
    if entry.engine == "helm":
        if capacity:
            return Edit(entry.path + "/values/target.yaml", ("replicas",), value)
        path = entry.path + "/values/release.yaml"
        repository, sha = value.split("@")
        reject_if(source["image"]["repository"] != repository, "source_mismatch")
        return Edit(path, ("image", "digest"), sha)
    path = entry.path + "/kustomization.yaml"
    if capacity:
        # Kustomize capacity changes require an existing, unambiguous transformer.
        rows = source.get("replicas", [])
        require(len(rows) == 1 and rows[0]["name"] == state.get("capacity_source"),
                "capacity_unconfirmed")
        return Edit(path, ("replicas", 0, "count"), value)
    images = source["images"]
    require(len(images) == 1, "binding_unconfirmed")
    repository, sha = value.split("@")
    reject_if(images[0].get("newName", images[0]["name"]) != repository, "source_mismatch")
    return Edit(path, ("images", 0, "digest"), sha)


def compare_sources(paths, edit, entries, selected, actual, expected, original):
    extra = paths - {edit.path}
    if extra:
        reject_if(any(path.startswith(e.path + "/") for path in extra for e in entries.values()
                      if e.instance != selected), "scope_exceeded")
        raise Stop("write_path_out_of_scope", "blocked")
    if paths:
        reject_if(canonical(actual) != canonical(expected) or canonical(expected) == canonical(original),
                  "source_field_out_of_scope")


def _assets(objects, state, value):
    if type(value) is int:
        name, = state["capacity_targets"]
        for key, obj in objects.items():
            if key[3] == "HorizontalPodAutoscaler":
                ref = obj["spec"]["scaleTargetRef"]
                reject_if(ref["kind"] == "Deployment" and ref["name"] == name, "capacity_not_owned")
        yield name, None
        return
    bindings = state.get("image_bindings")
    require(isinstance(bindings, list) and bindings, "binding_unconfirmed")
    require(len({tuple(pair) for pair in bindings}) == len(bindings), "binding_unconfirmed")
    for binding in sorted(bindings):
        require(isinstance(binding, list) and len(binding) == 2 and all(binding), "binding_unconfirmed")
        yield tuple(binding)


def _field(obj, container):
    if container is None:
        require(type(obj["spec"].get("replicas")) is int, "capacity_unconfirmed")
        return obj["spec"], "replicas"
    boxes = obj["spec"]["template"]["spec"]["containers"]
    selected = [box for box in boxes if box["name"] == container]
    reject_if(len(selected) != 1, "image_binding_incomplete")
    return selected[0], "image"


def _same(a, b):
    return a.keys() == b.keys() and all(canonical(a[k]) == canonical(b[k]) for k in a)


def effective_changes(entry, state, before, after, value, written):
    """Build the *only* authorized final object set from the original rendering."""
    reject_if(before.keys() != after.keys(), "scope_exceeded")
    for instance in before:
        reject_if(instance != entry.instance and not _same(before[instance], after[instance]),
                  "scope_exceeded")
    original, candidate = before[entry.instance], after[entry.instance]
    expected = deepcopy(original)
    changes = []
    for name, container in _assets(original, state, value):
        key = (entry.cluster, entry.namespace, "apps", "Deployment", name)
        if container is not None:
            reject_if(key not in original, "image_binding_incomplete")
        require(key in original, "binding_unconfirmed")
        reject_if(key not in candidate, "target_not_affected")
        field, prop = _field(expected[key], container)
        old = field[prop]
        if container is not None:
            require(IMAGE.fullmatch(old) and len(old) <= 200, "binding_unconfirmed")
            reject_if(old.split("@")[0] != value.split("@")[0], "source_mismatch")
        final, _ = _field(candidate[key], container)
        if final[prop] != value:
            reject_if(written and container is not None, "image_binding_incomplete")
            raise Stop("target_not_affected", "blocked")
        if old != value:
            field[prop] = value
            changes.append(dict(object="/".join(key), container=container, field=prop,
                                before=str(old), after=str(value)))
    reject_if(not _same(expected, candidate), "effective_field_out_of_scope")
    reject_if(bool(changes) != written, "target_not_affected")
    return changes
