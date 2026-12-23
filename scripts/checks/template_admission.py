"""Read-only policy for an independent merge controller. Never load this module from a PR.

The controller supplies authenticated host facts and a repository-scoped policy.
This module neither authenticates a receipt nor publishes a GitHub check.
"""
from pathlib import Path
import re
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "delivery"))
import template_integrity as integrity

CONTROLS = (".github", "scripts/checks", "scripts/delivery", "delivery/standard",
            "delivery/examples/template-integrity", "tests/checks", "tests/delivery")


def require(condition, reason):
    if not condition:
        raise ValueError(reason)


def commit(value):
    require(isinstance(value, str) and re.fullmatch("[0-9a-f]{40}", value) and value != "0" * 40,
            "expected_pinned_commit")
    return value


def admit(repo, *, base, head, merge, repository_id, issuer_id, run_id, attempt, facts, role="closed",
          authority=None, retained=()):
    """Check one exact proposed update. The caller must atomically compare and swap base -> merge.

    Use a fresh host snapshot for every attempt. Neither the policy nor facts are PR inputs.
    Missing fields, exceptions and all non-success outcomes must block the update.
    """
    base, head, merge = (commit(value) for value in (base, head, merge))
    require(role in ("closed", "publish", "import"), "unknown_role")
    require((role == "import") == (authority is not None), "publisher_policy_mismatch")
    if authority is not None:
        commit(authority)
    retained = [commit(value) for value in retained]
    for key, expected in (("repository_id", repository_id), ("issuer_id", issuer_id),
                          ("run_id", run_id), ("attempt", attempt)):
        require(type(expected) is int and expected > 0 and type(facts.get(key)) is int
                and facts[key] == expected, "wrong_" + key)
    require(facts.get("merge") == merge and facts.get("result") == "success", "unverified_candidate")
    require(facts.get("reviewed_merge") == merge, "missing_or_stale_approval")
    require(integrity.git(repo, "rev-list", "-1", "--parents", merge).decode().split()
            == [merge, base, head], "stale_merge_parents")
    require(integrity.git(repo, "rev-parse", "--verify", "refs/heads/main").decode().strip()
            == base, "base_moved")

    controls = integrity.git(repo, "diff-tree", "--no-ext-diff", "--no-renames", "-r", "--name-only",
                             "-z", base, merge, "--", *CONTROLS)
    if controls:
        require(facts.get("policy_reviewed_merge") == merge, "policy_review_required")
    report = integrity.inspect(repo, "compare", base=base, head=merge, authority=authority, retained=retained)
    if report["issues"]:
        raise ValueError(report["issues"][0]["reason"])
    require(report.get("base") == base and report.get("head") == merge
            and report["status"] in ("empty", "unchanged", "review_required"), "incomplete_comparison")
    if report["status"] == "review_required":
        require(role != "closed", "publication_disabled")
        require(not controls, "separate_policy_and_publication")
        require(facts.get("templates_tested_merge") == merge, "template_tests_required")
    return report
