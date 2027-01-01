"""Read exact Git objects, never the index, filters, worktree files or a remote."""
from dataclasses import dataclass
import io
from pathlib import Path
import re

from ..core.result import reject_if, require
from .process import run

OID = re.compile(r"(?:[a-f0-9]{40}|[a-f0-9]{64})")
LABEL = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,99}")
REF = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_./-]{0,159}")
MAX_BYTES = 64 << 20


def label(value):
    require(isinstance(value, str) and LABEL.fullmatch(value), "invalid_identifier")
    return value


def reference(value):
    require(isinstance(value, str) and REF.fullmatch(value) and ".." not in value
            and "//" not in value, "invalid_reference")
    return value


def relative(value):
    require(isinstance(value, str) and value and not value.startswith("/")
            and all(re.fullmatch(r"[\w.-]+", p) and p.lower() not in {".", "..", ".git"}
                    for p in value.split("/")), "unsafe_path")
    return value


@dataclass(frozen=True)
class Snapshot:
    role: str
    name: str
    ref: str
    commit: str
    root: Path
    blobs: dict

    def record(self):
        return dict(role=self.role, repository=self.name, ref=self.ref, commit=self.commit)


def checkout(role, spec, destination, *, legacy=False, observe=False):
    """Materialize plain blobs in a newly created, private temporary directory."""
    repo = Path(spec["path"])
    require(repo.is_absolute() and repo.is_dir() and (repo / ".git").is_dir()
            and not (repo / ".git").is_symlink(), "snapshot_unavailable")
    ref = reference(spec["ref"])
    name = reference(spec["name"])

    def git(*args, **kwargs):
        return run("git", ["--no-replace-objects", "-c", "core.fsmonitor=false", *args],
                   cwd=repo, failure="snapshot_unavailable", **kwargs)

    def resolve(expr):
        return git("rev-parse", "--verify", "--end-of-options", expr).decode().strip()

    # A delivery branch may have a same-named tag. Resolve the branch explicitly.
    revision = ref
    if role == "target" and not legacy and not ref.startswith("refs/heads/"):
        revision = "refs/heads/" + ref
    commit = resolve(revision + "^{commit}")
    require(OID.fullmatch(commit), "snapshot_unavailable")
    if not observe:
        require(OID.fullmatch(spec.get("commit", "")), "snapshot_unavailable")
        reject_if(commit != spec["commit"], "snapshot_mismatch")
    if "tree" in spec:
        reject_if(resolve(commit + "^{tree}") != spec["tree"], "snapshot_mismatch")
    # The historical repositories also contain unrelated infrastructure links.
    scope = ["delivery/standard/config.json", "clusters", "apps"] if legacy else []
    listing = git("ls-tree", "-rlz", commit, "--", *scope)
    entries, size = [], 0
    blobs = {}
    for line in listing.split(b"\0"):
        if not line:
            continue
        header, raw = line.split(b"\t", 1)
        mode, kind, oid, length = header.split()
        require(mode in (b"100644", b"100755") and kind == b"blob", "unsafe_path")
        size += int(length)
        require(size <= MAX_BYTES and len(entries) < 12000, "snapshot_too_large")
        blobs[raw.decode()] = (mode, oid)
        entries.append((oid, relative(raw.decode()), int(length)))
    require(entries, "snapshot_unavailable")
    stream = io.BytesIO(git("cat-file", "--batch", data=b"".join(oid+b"\n" for oid, _, _ in entries),
                            limit=MAX_BYTES + (2 << 20)))
    root = destination / role
    root.mkdir()
    for oid, path, length in entries:
        require(stream.readline().split() == [oid, b"blob", str(length).encode()], "snapshot_unavailable")
        buf = stream.read(length)
        require(len(buf) == length and stream.read(1) == b"\n", "snapshot_unavailable")
        target = root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("xb") as out:
            out.write(buf)
    require(not stream.read(1), "snapshot_unavailable")
    return Snapshot(role, name, ref, commit, root, blobs)
