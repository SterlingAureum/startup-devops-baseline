"""Serialize the checked route and consume it from an exact trusted checks run."""
import argparse
from html import escape
import json
import os
from pathlib import Path
import re


def flag(outputs, key):
    value = outputs[key]
    if value not in ("true", "false"):
        raise ValueError(f"Invalid route output {key}")
    return value == "true"


def record(outputs, env):
    event = env["GITHUB_EVENT_NAME"]
    on_main = env["GITHUB_REF"] == "refs/heads/main"
    if not outputs["application_id"]:
        raise ValueError("Missing application ID in the checked route")
    automatic = event == "push" and flag(outputs, "application")
    requested = event == "workflow_dispatch" and env["REQUEST_PUBLISH"] == "true"
    runtime = json.loads(outputs["runtime_targets"])
    if not isinstance(runtime, list) or not all(isinstance(name, str) for name in runtime):
        raise ValueError("Invalid runtime target list")
    return {
        "schema_version": 1, "application_id": outputs["application_id"],
        "repository": env["GITHUB_REPOSITORY"], "event": event,
        "ref": env["GITHUB_REF"], "base": outputs["base"], "head": env["GITHUB_SHA"],
        "producer": {"run_id": env["GITHUB_RUN_ID"], "run_attempt": env["GITHUB_RUN_ATTEMPT"],
                     "job": "quality-gates"},
        "routed_checks": {key: flag(outputs, key) for key in ("tests", "iac", "platform", "render")},
        "additional_tasks": json.loads(outputs["additional_tasks"]),
        "render_environments": json.loads(outputs["environments"]),
        "push_runtime_targets": runtime if event == "push" and on_main else [],
        "propose_test_on_verified_dev": event == "push" and on_main and flag(outputs, "propose_test"),
        "publish_apps": json.loads(outputs["publish_apps"]) if on_main and event in ("push", "workflow_dispatch") else [],
        "publish_image": on_main and (automatic or requested),
    }


def publish_intent(plan, parent, repository):
    expected = {
        "repository": repository, "head": parent["head_sha"], "event": parent["event"],
        "ref": "refs/heads/main",
        "producer": {"run_id": str(parent["id"]), "run_attempt": str(parent["run_attempt"]),
                     "job": "quality-gates"},
    }
    if (parent["conclusion"] != "success" or parent["event"] not in ("push", "workflow_dispatch")
            or parent["head_branch"] != "main" or parent["head_repository"]["full_name"] != repository
            or parent["path"] != ".github/workflows/delivery-validate.yaml"):
        raise ValueError("Unexpected upstream checks run")
    if (type(plan["schema_version"]) is not int or plan["schema_version"] != 1
            or any(plan.get(key) != value for key, value in expected.items())
            or not re.fullmatch(r"[0-9a-f]{40}", plan["base"])
            or type(plan["publish_image"]) is not bool):
        raise ValueError("Plan does not match the successful upstream checks run")
    return plan["publish_image"]


def code(value):
    return "<code>" + escape(" ".join(value.splitlines())).replace("`", "&#96;") + "</code>"


def publication_summary(plan):
    apps = [plan["application_id"]] if plan["publish_image"] else []
    apps.extend(plan.get("publish_apps", []))
    requested = ", ".join(map(code, apps)) or "none"
    return f"Image publication requested: {requested}."


def write_summary(stream, plan, results):
    print("### Checked delivery plan\n", file=stream)
    passed = [code(job) for job, result in results.items() if result.get("result") == "success"]
    pr = re.fullmatch(r"refs/pull/([0-9]+)/merge", plan["ref"])
    if plan["event"] == "pull_request" and pr:
        server = os.getenv("GITHUB_SERVER_URL", "https://github.com")
        print(f"- [PR #{pr[1]}]({server}/{plan['repository']}/pull/{pr[1]}) (merge preview)", file=stream)
    else:
        print(f"- Event: {code(plan['event'])} on {code(plan['ref'])}", file=stream)
    if passed:
        print("- Passed jobs: " + ", ".join(passed), file=stream)
    if plan["routed_checks"]["tests"]:
        print("- Standard app checks: " + code(plan["application_id"]), file=stream)
    if plan["render_environments"]:
        print("- Environment renders: " + ", ".join(map(code, plan["render_environments"])), file=stream)
    for task in plan["additional_tasks"]:
        if "environment" in task:
            check = "deployment checks for " + code(task["environment"])
        else:
            scan = plan["event"] == "pull_request" and task.get("scan_image")
            check = "source and image scan" if scan else "source"
        print(f"- Additional app: {code(task['app'])} ({check})", file=stream)
    print("- " + publication_summary(plan), file=stream)
    print("\n<details><summary>Plan JSON (application_id identifies the standard app)</summary>\n", file=stream)
    print("```json\n" + json.dumps(plan, indent=2) + "\n```\n\n</details>", file=stream)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["record", "consume"])
    parser.add_argument("file", type=Path)
    args = parser.parse_args()
    if args.action == "consume":
        parent = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text())["workflow_run"]
        plan = json.loads(args.file.read_text())
        publish = publish_intent(plan, parent, os.environ["GITHUB_REPOSITORY"])
        apps = plan.get("publish_apps", [])
        if not isinstance(apps, list) or not all(isinstance(n, str) and re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", n) for n in apps):
            raise ValueError("Invalid checked additional application list")
        with open(os.environ["GITHUB_OUTPUT"], "a") as stream:
            print("apps=" + json.dumps(apps, separators=(",", ":")), file=stream)
            print("application=" + json.dumps(publish), file=stream)
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a") as stream:
            print(f"Consumed checks plan from run {parent['id']}, attempt {parent['run_attempt']}. "
                  f"Checked revision: `{parent['head_sha']}`. " + publication_summary(plan), file=stream)
        return
    results = json.loads(os.environ["RESULTS"])
    plan = record(results["route"]["outputs"], os.environ)
    content = json.dumps(plan, indent=2)
    args.file.write_text(content + "\n")
    with open(os.environ["GITHUB_STEP_SUMMARY"], "a") as stream:
        write_summary(stream, plan, results)


if __name__ == "__main__":
    main()
