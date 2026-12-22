"""Require every applicable current CI job to finish successfully."""
import json
import os
from pathlib import Path
import re
import sys


def validate(results, event, sha):
    mandatory = {"route", "repository", "unit", "template-integrity"}
    if any(results.get(name, {}).get("result") != "success" for name in mandatory):
        raise ValueError("A mandatory check did not complete successfully")
    checked = results["template-integrity"].get("outputs", {}).get("checked_sha")
    if not re.fullmatch(r"[0-9a-f]{40}", sha) or sha == "0" * 40 or checked != sha:
        raise ValueError("Template verification did not cover this event commit")
    outputs = results["route"].get("outputs", {})
    applicable = set(mandatory)
    for output, job in (("tests", "application"), ("render", "render"), ("platform", "platform"), ("iac", "iac")):
        if outputs.get(output) not in ("true", "false"):
            raise ValueError("Missing or invalid routing output: " + output)
        if outputs[output] == "true":
            applicable.add(job)
    tasks = json.loads(outputs["additional_tasks"])
    if not isinstance(tasks, list):
        raise ValueError("Invalid additional application route")
    if tasks:
        applicable.add("additional-apps")
    if outputs["render"] == "true":
        environments = json.loads(outputs.get("environments", "null"))
        catalog = Path(__file__).resolve().parents[2] / "delivery/standard/config.json"
        supported = json.loads(catalog.read_text())["environments"]
        if not isinstance(environments, list) or not environments or any(
            name not in supported for name in environments
        ):
            raise ValueError("Rendering requires explicit supported environments")
    if event == "pull_request":
        applicable.add("promotion")
    elif event not in ("push", "workflow_dispatch"):
        raise ValueError("Unexpected CI event")
    for name in applicable:
        if results.get(name, {}).get("result") != "success":
            raise ValueError("Applicable check did not succeed: " + name)
    if any(item.get("result") not in ("success", "skipped") for item in results.values()):
        raise ValueError("A check failed, was cancelled or has an unknown result")


if __name__ == "__main__":
    try:
        validate(json.loads(os.environ["RESULTS"]), os.environ["GITHUB_EVENT_NAME"], os.environ["GITHUB_SHA"])
    except (KeyError, TypeError, ValueError) as error:
        sys.exit(str(error))
    print("All applicable current delivery checks passed")
