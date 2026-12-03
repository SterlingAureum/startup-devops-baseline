"""Point the checked-in GitOps sources at the GitHub fork cloned as origin."""
import argparse
from pathlib import Path
import re
import subprocess

ROOT = Path(__file__).resolve().parents[2]
UPSTREAM = "https://github.com/SterlingAureum/startup-devops-baseline.git"


def origin_url(remote):
    match = re.fullmatch(r"(?:https://github\.com/|git@github\.com:|ssh://git@github\.com/)"
                         r"([A-Za-z0-9-]+/[A-Za-z0-9_.-]+)", remote)
    if not match:
        raise ValueError("Expected origin to be a credential-free github.com HTTPS or SSH clone URL")
    slug = match[1].removesuffix(".git")
    if slug.split("/")[1] in ("", ".", ".."):
        raise ValueError("Invalid origin repository name")
    url = f"https://github.com/{slug}.git"
    if url.lower() == UPSTREAM.lower():
        raise ValueError("Clone your fork first. The current origin is the upstream repository.")
    return url


def prepare(root, url, preview, codeowner=None):
    paths = subprocess.check_output(
        ["git", "ls-files", "-z", "--", "clusters", "config/environments.example.yaml"], cwd=root)
    changed = []
    for raw in paths.split(b"\0"):
        if not raw:
            continue
        path = root / raw.decode()
        if path.suffix not in (".yaml", ".yml") or path.is_symlink():
            continue
        before = path.read_bytes()
        after = before.replace(UPSTREAM.encode(), url.encode())
        if before != after:
            changed.append((path, after))
    owners = root / ".github/CODEOWNERS"
    if owners.is_file() and not owners.is_symlink():
        handle = codeowner or "@" + url.split("/")[3]
        if not re.fullmatch(r"@[A-Za-z0-9-]+(?:/[A-Za-z0-9_-]+)?", handle):
            raise ValueError("Expected --codeowner @user or @org/team")
        before = owners.read_bytes()
        after = b"".join(re.sub(rb"(?<=\s)@SterlingAureum(?=\s|$)", handle.encode(), line)
                         if not line.lstrip().startswith(b"#") else line
                         for line in before.splitlines(keepends=True))
        if before != after:
            changed.append((owners, after))
    identity_example = root / "infra/terraform/aws/runtime-identities/terraform.tfvars.example"
    if identity_example.is_file():
        before = identity_example.read_bytes()
        upstream_slug = UPSTREAM.removeprefix("https://github.com/").removesuffix(".git")
        slug = url.removeprefix("https://github.com/").removesuffix(".git")
        after = before.replace(f'github_repository = "{upstream_slug}"'.encode(),
                               f'github_repository = "{slug}"'.encode())
        if before != after:
            changed.append((identity_example, after))
    for path, after in changed:
        print(path.relative_to(root))
        if not preview:
            path.write_bytes(after)
    return len(changed)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dry-run", action="store_true", help="Show the files that would change")
    parser.add_argument("--codeowner", help="Reviewer with write access (default: personal fork owner)")
    args = parser.parse_args()
    try:
        remote = subprocess.check_output(["git", "remote", "get-url", "origin"], cwd=ROOT, text=True)
        url = origin_url(remote.strip())
        print(f"GitOps repository: {url}")
        count = prepare(ROOT, url, args.dry_run, args.codeowner)
        print(f"{count} file(s) {'would change' if args.dry_run else 'changed'}.")
    except (OSError, ValueError, subprocess.CalledProcessError) as error:
        parser.exit(1, f"Failed to prepare fork: {error}\n")


if __name__ == "__main__":
    main()
