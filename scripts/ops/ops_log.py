"""Human-readable diagnostics for the AWS lifecycle. Child output remains owned by its caller."""
from contextlib import contextmanager
from contextvars import ContextVar
import re
import shlex
import subprocess
import sys
import time

from configuration import OpsError


_context = ContextVar("ops_log_context", default=("", False))


@contextmanager
def session(environment, operation, verbose):
    token = _context.set((f"{environment}/{operation}", verbose))
    try:
        yield
    finally:
        _context.reset(token)


def event(kind, message):
    target, _ = _context.get()
    # Keep paths and target names from introducing extra log records.
    prefix = f"[{kind}] {target}".rstrip()
    line = f"{prefix} {message}"
    print("".join(char if char.isprintable() else ascii(char)[1:-1] for char in line), file=sys.stderr, flush=True)


@contextmanager
def phase(name, *, failure=None):
    start = time.monotonic()
    event("stage", name)
    try:
        yield
    except (Exception, KeyboardInterrupt):
        event("stopped", f"{name} ({time.monotonic() - start:.1f}s). {failure or ''}".rstrip())
        raise
    else:
        event("ok", f"{name} ({time.monotonic() - start:.1f}s)")


def describe(argv, private=False):
    """Return display arguments and whether this command is visible at default verbosity."""
    tool, *args = map(str, argv)
    if tool == "terraform":
        prefix = [tool]
        if args and args[0].startswith("-chdir="):
            prefix.append(args.pop(0))
        verb = args.pop(0) if args else ""
        if verb not in {"plan", "init", "apply", "state", "output", "show"}:
            return prefix + ["[arguments withheld]"], True
        prefix.append(verb)
        if private:
            return prefix + ["[arguments withheld]"], verb in {"apply", "init", "plan"}
        safe = []
        for arg in args:
            if arg in {"-var", "-backend-config"}:
                safe.extend([arg, "[additional arguments withheld]"])
                break
            if re.fullmatch(r"-var=(database_mode=(none|cnpg)|retained_database_(bucket|secret)=(true|false)|expected_account_id=[0-9]{12})", arg):
                safe.append(arg)
            elif arg.startswith("-var="):
                safe.append("-var=[REDACTED]")
            elif arg.startswith("-backend-config=") and "=" in arg[len("-backend-config="):] and not arg.startswith("-backend-config=path="):
                safe.append("-backend-config=[REDACTED]")
            elif (arg in {"pull", "-json", "-reconfigure", "-input=false", "-destroy", "-refresh-only"}
                  or arg.startswith(("-out=", "-target=", "-lock-timeout=", "-var-file=", "-backend-config="))
                  or arg.startswith("/") and verb in {"apply", "show"}):
                safe.append(arg)
            else:
                safe.append("[REDACTED]")
        return prefix + safe, verb in {"apply", "init", "plan"}

    if tool == "aws" and len(args) >= 2:
        service, verb = args[:2]
        if not re.fullmatch(r"[a-z0-9]+", service) or not re.fullmatch(r"[a-z][a-z0-9-]*", verb):
            return [tool, "[arguments withheld]"], True
        visible = not verb.startswith(("describe-", "list-", "get-"))
        if private or verb in {"get-secret-value", "put-secret-value"}:
            return [tool, service, verb, "[private arguments]"], visible
        # Only the target and routing options are relevant to the execution trace.
        safe = [tool, service, verb]
        options = iter(args[2:])
        for opt in options:
            if opt in {"--name", "--alias", "--region", "--bucket", "--volume-id", "--secret-id",
                       "--kubeconfig", "--network-interface-id", "--group-id", "--hosted-zone-id", "--output"}:
                safe.extend([opt, next(options, "")])
            elif opt == "--dry-run":
                safe.append(opt)
            else:
                safe.append("[additional arguments withheld]")
                break
        return safe, visible

    if tool == "kubectl":
        safe = [tool]
        while len(args) >= 2 and args[0] in {"--kubeconfig", "--context", "-n", "--namespace"}:
            safe.extend(args[:2])
            del args[:2]
        verb = args.pop(0) if args else ""
        visible = verb not in {"get", "logs", "describe", "kustomize"}
        if verb not in {"get", "logs", "describe", "kustomize", "apply", "create", "delete",
                        "patch", "scale", "annotate", "wait", "rollout"}:
            return safe + ["[arguments withheld]"], True
        safe.append(verb)
        if private:
            return safe + ["[private arguments]"], visible
        for arg in args:
            if (arg.startswith("-") and not arg.startswith("--") and arg not in {"-n", "-o", "-f", "-l", "-c", "-"}
                    or arg in {"--", "exec"} or "://" in arg or
                    not re.fullmatch(r"[a-zA-Z0-9_./:@-]+|--(?:timeout|request-timeout|replicas|current-replicas|wait|type|for)=[a-zA-Z0-9_.=-]+", arg)
                    or arg.startswith("--") and arg.split("=")[0] not in {
                        "--ignore-not-found", "--wait", "--current-replicas", "--replicas", "--timeout",
                        "--request-timeout", "--server-side", "--for", "--type", "--all", "--overwrite"}):
                return safe + ["[additional arguments withheld]"], visible
            safe.append(arg)
        return safe, visible

    return [tool, "[arguments withheld]"], True


def error_detail(argv, stderr, *, private):
    if private:
        return "private payload suppressed"
    # Callers use these service codes for idempotency and optimistic concurrency.
    aws_error = re.search(r"\([A-Za-z0-9.]+\) when calling the [A-Za-z0-9]+ operation", stderr)
    if argv[0] == "aws" and aws_error:
        return aws_error.group()
    if argv[0] == "kubectl" and "(Conflict)" in stderr:
        return "(Conflict)"
    if argv[0] == "kubectl" and "resourceVersion" in stderr and "test failed" in stderr:
        return "resourceVersion test failed"
    # Backend files, stdin manifests and remote responses can be echoed in stderr.
    # Report recognized diagnoses without including their adjacent source excerpts.
    for reason in ("AccessDenied", "NoSuchBucket", "ExpiredToken", "InvalidClientTokenId",
                   "Forbidden", "Unauthorized", "NotFound", "InvalidAccessKeyId",
                   "No valid credential sources found", "Unable to locate credentials",
                   "Error acquiring the state lock", "context deadline exceeded",
                   "connection refused", "no such host", "i/o timeout"):
        if reason in stderr:
            return reason
    return "diagnostic withheld; check the indicated command and inputs"


def invoke(function, argv, *, private=False, **kwargs):
    """Trace the actual invocation; never inspect env, stdin or returned payloads."""
    safe, visible = describe(argv, private)
    label = shlex.join(safe)
    show = visible or _context.get()[1]
    start = time.monotonic()
    if show:
        event("run", label)
    try:
        result = function(argv, **kwargs)
    except subprocess.CalledProcessError as error:
        event("error", f"{label} (exit {error.returncode})")
        stderr = error.stderr or ""
        if isinstance(stderr, bytes):
            stderr = stderr.decode(errors="replace")
        detail = error_detail(argv, stderr, private=private) if stderr else "see tool diagnostics above"
        raise OpsError(f"{label} failed (exit {error.returncode}): {detail}") from None
    except (OSError, KeyboardInterrupt, subprocess.TimeoutExpired) as error:
        event("stopped", f"{label} ({type(error).__name__})")
        if isinstance(error, subprocess.TimeoutExpired):
            raise OpsError(f"{safe[0]} timed out; private arguments withheld") from None
        raise
    rc = getattr(result, "returncode", 0)
    if isinstance(rc, int) and rc:
        event("exit", f"{label} (exit {rc}, {time.monotonic() - start:.1f}s)")
    elif show:
        event("ok", f"{label} ({time.monotonic() - start:.1f}s)")
    return result
