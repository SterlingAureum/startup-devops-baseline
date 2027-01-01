"""Make a disposable candidate, or inspect an exact proposed content commit."""
import shutil

import yaml

from ..core.changes import compare_sources, edit_for
from ..core.result import reject_if, require
from .git_read import checkout
from .render import mapping


def prepare(context, area, target, entries, selected, state, value, records):
    if selected.engine == "helm":
        filename = "values/target.yaml" if type(value) is int else "values/release.yaml"
    else:
        filename = "kustomization.yaml"
    source = mapping(target.root / selected.path / filename)
    edit = edit_for(selected, value, state, source)
    expected = edit.apply(source)
    if "candidate_commit" in context:
        commit = context["candidate_commit"]
        spec = dict(path=context["repos"]["target"]["path"], ref=commit,
                    commit=commit, name=target.name)
        candidate = checkout("candidate", spec, area)
        records.append(candidate.record())
        root = candidate.root
        before, after = target.blobs, candidate.blobs
        changed = {p for p in before.keys() | after.keys() if before.get(p) != after.get(p)}
        reject_if(edit.path not in after or before[edit.path][0] != after[edit.path][0],
                  "write_path_out_of_scope")
    else:
        root = shutil.copytree(target.root, area / "candidate")
        changed = set()
        if expected != source:
            (root / edit.path).write_text(yaml.safe_dump(expected, sort_keys=False), encoding="utf-8")
            changed.add(edit.path)
    require(len(edit.path) <= 200, "layout_unresolved")
    compare_sources(changed, edit, entries, selected.instance, mapping(root / edit.path), expected, source)
    return root, edit, bool(changed)
