"""Installed command and Python module share the same output and exit codes."""
import argparse
from pathlib import Path
import re
import sys

from .contracts.io import EXIT, Invalid, canonical, read_object, validate
from .core.result import Stop


class Parser(argparse.ArgumentParser):
    def error(self, message):
        # argparse may include the value of an unrecognized option.
        self.exit(2, "Invalid arguments. See sdb --help.\n")


def arguments(argv):
    parser = Parser(prog="sdb", description="Inspect local Git snapshots. Read only.",
                    allow_abbrev=False)
    commands = parser.add_subparsers(required=True, dest="command")
    for name, description in (("inspect", "List declared consumers and installation gaps"),
                              ("plan", "Preview a delivery-request/v1 without writing")):
        command = commands.add_parser(name, help=description, allow_abbrev=False)
        source = command.add_mutually_exclusive_group(required=True)
        source.add_argument("--context", help="Installed context name")
        source.add_argument("--repo", type=Path, help="Local legacy repository for observation only")
        command.add_argument("--revision", help="Branch, tag or commit in --repo (default HEAD)")
        command.add_argument("--output", choices=("text", "json"), default="text")
        if name == "inspect":
            command.add_argument("--app", help="Show only this application's candidates")
        else:
            command.add_argument("--request", required=True, type=Path, help="Request JSON file")
    args = parser.parse_args(argv)
    if args.revision is not None and args.repo is None:
        parser.error("revision")
    for identifier in (args.context, getattr(args, "app", None)):
        if identifier is not None and not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,99}", identifier):
            parser.error("name")
    return args


def display(command, result, notes):
    lines = ["READ ONLY  " + command.upper()]
    for snap in result["snapshots"]:
        lines.append(f"  Source      {snap['repository']} @ {snap['commit']}")
    if command == "inspect":
        for item in result["entries"]:
            lines.append(f"  Candidate   {item['root']}  {item['app']}  {item['path']} "
                         f"@ {item['ref']}  {item['cluster']}/{item['namespace']}")
            for choice in item.get("installations", []):
                mode = "tracking" if choice["tracking"] else "fixed"
                at = "at snapshot" if choice["matches_snapshot"] else "different revision"
                lines.append(f"    Context   {choice['cluster']}/{choice['instance']}  {mode}  {at}")
            for binding in item["objects"]:
                lines.append(f"    Object    {binding}")
        lines.extend("  Excluded    " + path + " (no binding)" for path in result["excluded"])
        lines.append("  Installation  " + result["installation"])
        lines.extend("  Missing     " + gap for gap in result["missing"])
    else:
        lines.append(f"  Request     {result['request_id']}  {result['decision'].upper()}")
        lines.extend("  Reason      " + reason for reason in result["reasons"])
        summary = result["summary"]
        if summary:
            lines.append(f"  Target      {summary['instance_id']}  {summary['target']['path']}")
            for delta in summary["changes"]:
                lines.append(f"  Change      {delta['field']}  {delta['before']} -> {delta['after']}")
            lines.append(f"  Reviews     {summary['required_reviews']}")
            lines.append("  Reverify    " + (", ".join(summary["scope"]["verify_after_merge"]) or "none"))
        lines.extend("  " + note for note in notes)
        lines.append("  Preview only. No deployment or qualification.")
    return "\n".join(lines)


def main(argv=None):
    args = arguments(argv)
    try:
        request = validate("request", read_object(args.request)) if args.command == "plan" else None
    except (Invalid, RecursionError):
        print("Invalid delivery request.", file=sys.stderr)
        return 2
    except OSError:
        print("Cannot read request.", file=sys.stderr)
        return 1

    try:
        from .application.preview import inspect, plan

        if args.repo is not None:
            context = {"layout": "legacy", "repos": {"target": {
                "path": str(args.repo.resolve()), "name": "local", "ref": args.revision or "HEAD"}}}
        else:
            directory = Path(sys.prefix) / "etc/sdb/contexts"
            context = read_object(directory / (args.context + ".json"))
        if request is None:
            result, notes = inspect(context, args.app), []
            status = 4 if result["missing"] else 0
        else:
            result, notes = plan(context, request)
            validate("plan", result)
            status = EXIT[result["decision"]]
        output = canonical(result) if args.output == "json" else display(args.command, result, notes).encode()
        sys.stdout.buffer.write(output + b"\n")
        sys.stdout.buffer.flush()
        return status
    except BrokenPipeError:
        sys.stdout = None
        return 1
    except Stop as exc:
        print("Cannot inspect snapshots (" + exc.reason + ").", file=sys.stderr)
        return 4
    except Exception:
        # Fail closed at the process boundary. Never forward a tool's stderr,
        # renderer output, raw source, connection information or private paths.
        print("Preview failed. Check the installation, context and local tools.", file=sys.stderr)
        return 1
