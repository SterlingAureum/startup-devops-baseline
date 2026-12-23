"""Evaluate a preselected release against a trusted snapshot and the protected branch.

Policy, source checkout, render tests and verified event data belong to the
caller. Never load them from the candidate. Require independent host review
in addition to this read-only check. Run the same checks after merging.
"""
from pathlib import Path
import re
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "delivery"))
import template_integrity as integrity


def require(value, reason):
    if not value:
        raise ValueError(reason)


def pinned(revision):
    require(isinstance(revision, str) and re.fullmatch("[0-9a-f]{40}", revision)
            and revision != "0" * 40, "expected_fixed_commit")


def check_release(repo, *, base, head, topic, policy=None, test=None):
    """Validate a single release batch. The default policy closes all new IDs.

    policy maps each approved complete batch (a frozenset of IDs) to a
    (role, trusted catalog commit) pair. An import uses the publisher's
    immutable catalog. A publisher uses a separately reviewed staging tree.
    The caller pins provenance before projecting either catalog.
    """
    for rev in (base, head, topic):
        pinned(rev)
    parents = integrity.git(repo, "rev-list", "-1", "--parents", head).decode().split()
    require(parents == [head, base, topic], "wrong_merge_parents")
    report = integrity.inspect(repo, "compare", base=base, head=head)
    require(report.get("base") == base and report.get("head") == head, "incomplete_comparison")
    if report["issues"]:
        raise ValueError(report["issues"][0]["reason"])
    if report["status"] in ("empty", "unchanged"):
        return report
    require(report["status"] == "review_required" and report["added"], "unexpected_comparison")
    require(policy is not None, "publication_closed")
    batch = frozenset(report["added"])
    require(batch in policy, "unapproved_batch")
    role, source = policy[batch]
    require(role in ("publish", "import"), "unknown_role")
    pinned(source)

    # Equal trees bind both PR and push to the exact topic the owner reviews.
    integrity.git(repo, "merge-base", "--is-ancestor", base, topic)
    def tree(rev):
        return integrity.git(repo, "rev-parse", "--verify", rev + "^{tree}")
    require(tree(topic) == tree(head), "merge_tree_changed")
    changes = integrity.git(repo, "diff-tree", "-r", "--no-ext-diff", "--no-renames", "--name-only",
                            "-z", base, head, "--").split(b"\0")
    for raw in filter(None, changes):
        name = integrity.managed_path(raw)
        require(name is not None and name[0] in batch, "release_only")

    # No new version may establish its own authority by supplying a new lock.
    verified = integrity.inspect(repo, "compare", base=base, head=head, authority=source)
    if verified["issues"]:
        raise ValueError(verified["issues"][0]["reason"])
    require(verified.get("authority") == source and verified["base"] == base and verified["head"] == head
            and verified["status"] == "review_required" and verified["added"] == report["added"],
            "incomplete_source_check")
    require(callable(test) and test(role, source, batch) is True, "template_tests_required")
    verified["release"] = {"role": role, "tested": True, "tree": tree(head).decode().strip()}
    return verified
