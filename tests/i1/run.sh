#!/usr/bin/env bash
# Use a disposable virtual environment with the CI tools installed.
set -euo pipefail
: "${VIRTUAL_ENV:?Supply a throwaway virtual environment for the installed tests}"
venv="$(cd "$VIRTUAL_ENV" && pwd -P)"
py="$venv/bin/python"
test -x "$py"
export PATH="$venv/bin:$PATH"
unset PYTHONPATH PYTHONHOME
export PIP_DISABLE_PIP_VERSION_CHECK=1 PIP_NO_INDEX=1
export KUBECONFIG=/dev/null HELM_NO_PLUGINS=1 GIT_ALLOW_PROTOCOL=file
export AWS_EC2_METADATA_DISABLED=true PYTHONDONTWRITEBYTECODE=1
root="$(git rev-parse --show-toplevel)"
cd "$root"
pin="$(git rev-parse --verify HEAD)"
selected=(pyproject.toml src/startup_devops_baseline tests/i1)
if [[ -n "$(git status --porcelain --untracked-files=all -- "${selected[@]}")" ]]; then
  echo 'Refusing to mix a committed build and dirty I1 inputs. Use a local test commit.' >&2
  exit 2
fi
temp="$(mktemp -d)"
trap 'rm -rf -- "$temp"' EXIT
mkdir "$temp/tree" "$temp/dist" "$temp/empty"
git archive "$pin" -- "${selected[@]}" | tar -x -C "$temp/tree"
cd "$temp/empty"
"$py" -I -c 'import sys; assert sys.prefix!=sys.base_prefix and sys.version_info>=(3,12)'
git --version
helm version --short
kubectl version --client
"$py" -I -m pip wheel --no-index --no-deps --no-build-isolation --wheel-dir "$temp/dist" "$temp/tree"
shopt -s nullglob
packages=("$temp"/dist/*.whl)
[[ ${#packages[@]} == 1 ]] || { echo 'Expected exactly one wheel' >&2; exit 1; }
"$py" -I -m pip install --no-index --no-deps --force-reinstall "${packages[0]}"
"$py" -I -m pip check
"$py" -I "$temp/tree/tests/i1/suite.py" "${packages[0]}" "$venv/bin/sdb"
test "$(git -C "$root" rev-parse HEAD)" = "$pin"
test -z "$(git -C "$root" status --porcelain --untracked-files=all -- "${selected[@]}")"
