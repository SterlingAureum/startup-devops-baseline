"""Print a disabled GitHub ruleset or audit one exported repository ruleset offline."""
import argparse
import json
from pathlib import Path
import re

ACTIONS_ID = 15368
ADMISSION = "trusted template admission"
APPROVALS = {"solo": 0, "team": 1, "enterprise": 2}
_STANDARD = object()


def profile(app_id=_STANDARD, branch="main", *, governance="team"):
    """Build a disabled proposal. Reviewer count and external checks are independent."""
    if governance not in APPROVALS:
        raise ValueError("Expected solo, team or enterprise")
    count = APPROVALS[governance]
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]*", branch):
        raise ValueError("Expected one literal branch name")
    checks = [{"context": name, "integration_id": ACTIONS_ID}
              for name in ("delivery quality-gates", "delivery template-integrity")]
    if app_id is not _STANDARD:
        if type(app_id) is not int or app_id <= 0 or app_id == ACTIONS_ID:
            raise ValueError("Supply the independently managed GitHub App ID")
        checks.append({"context": ADMISSION, "integration_id": app_id})
    return {
        "name": "template-admission-" + branch if governance == "team" else f"{governance}-{branch}-protection",
        "target": "branch",
        "enforcement": "disabled",
        "bypass_actors": [],
        "conditions": {"ref_name": {"include": ["refs/heads/" + branch], "exclude": []}},
        "rules": [
            {"type": "deletion"},
            {"type": "non_fast_forward"},
            {"type": "pull_request", "parameters": {
                "allowed_merge_methods": ["merge"],
                "required_approving_review_count": count,
                "require_code_owner_review": count > 0,
                "dismiss_stale_reviews_on_push": count > 0,
                "require_last_push_approval": count > 0,
                "required_review_thread_resolution": True,
            }},
            {"type": "required_status_checks", "parameters": {
                "strict_required_status_checks_policy": True,
                "do_not_enforce_on_create": False,
                "required_status_checks": checks,
            }},
        ],
    }


def audit(actual, expected, *, repository=None):
    """Detect drift from this exact profile. Missing visibility must fail closed."""
    errors = [key for key in ("target", "conditions", "bypass_actors") if actual.get(key) != expected[key]]
    if actual.get("enforcement") != "active":
        errors.append("enforcement")
    if repository is not None:
        if not re.fullmatch(r"[\w.-]+/[\w.-]+", repository, re.ASCII):
            raise ValueError("Expected an owner/repository name")
        if actual.get("source_type") != "Repository" or actual.get("source") != repository:
            errors.append("source")
    if actual.get("current_user_can_bypass", "never") != "never":
        errors.append("current_user_can_bypass")
    for rule in expected["rules"]:
        name = rule["type"]
        matches = [candidate for candidate in actual["rules"] if candidate["type"] == name]
        if len(matches) != 1:
            errors.append(name)
            continue
        params = matches[0].get("parameters", {})
        if (name == "pull_request" and rule["parameters"]["required_approving_review_count"] == 0
                and params.get("required_reviewers", []) != []):
            errors.append("pull_request.required_reviewers")
        for key, value in rule.get("parameters", {}).items():
            observed = params.get(key)
            if key == "required_status_checks" and isinstance(observed, list):
                # Preserve unrelated required checks. Verify every managed context.
                if (any(item["context"] == ADMISSION for item in observed)
                        and not any(check["context"] == ADMISSION for check in value)):
                    errors.append(ADMISSION + " (specify --app-id to verify)")
                for check in value:
                    bindings = [item.get("integration_id") for item in observed if item["context"] == check["context"]]
                    if len(bindings) != 1 or type(bindings[0]) is not int or bindings[0] != check["integration_id"]:
                        errors.append(check["context"])
            elif type(value) is not type(observed) or value != observed:
                errors.append(name + "." + key)
    return errors


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--profile", choices=APPROVALS, default="team",
                        help="Governance policy selected by the operator (default: team)")
    parser.add_argument("--app-id", type=int, default=_STANDARD,
                        help="Also require trusted template admission from this dedicated GitHub App ID")
    parser.add_argument("--branch", default="main")
    parser.add_argument("--audit", type=Path, help="Detailed single-ruleset JSON exported by a repository admin")
    parser.add_argument("--repository", help="Also check the repository source in a detailed API response")
    args = parser.parse_args()
    if args.repository is not None and not args.audit:
        parser.error("--repository requires --audit")
    try:
        expected = profile(args.app_id, args.branch, governance=args.profile)
        if not args.audit:
            print(json.dumps(expected, indent=2))
            return
        errors = audit(json.loads(args.audit.read_text()), expected, repository=args.repository)
        if errors:
            parser.exit(1, "Ruleset mismatch in " + ", ".join(errors) + "\n")
    except (OSError, KeyError, TypeError, ValueError, AttributeError) as error:
        parser.error(str(error))
    mode = args.profile if args.app_id is _STANDARD else args.profile + " with external admission"
    print(f"Exported ruleset matches the {mode} template protection profile")


if __name__ == "__main__":
    main()
