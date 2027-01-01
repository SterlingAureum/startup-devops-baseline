"""Run only local, fixed tools. Do not pass credentials or tool configuration."""
import os
from pathlib import Path
import shutil
import signal
import subprocess
import tempfile

from ..core.result import Stop


def run(tool, args, *, cwd, failure, data=b"", timeout=20, limit=16 << 20):
    if tool not in {"git", "helm", "kubectl"}:
        raise ValueError("Unexpected executable")
    path = os.pathsep.join(p for p in os.get_exec_path() if os.path.isabs(p))
    executable = shutil.which(tool, path=path)
    if not executable:
        raise RuntimeError("Local tool missing")
    with tempfile.TemporaryDirectory() as home, tempfile.TemporaryFile() as output:
        env = dict(PATH=path, HOME=home, TMPDIR=home, LANG="C.UTF-8",
                   GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull,
                   GIT_OPTIONAL_LOCKS="0", GIT_NO_LAZY_FETCH="1", GIT_ALLOW_PROTOCOL="",
                   GIT_TERMINAL_PROMPT="0", GIT_NO_REPLACE_OBJECTS="1",
                   KUBECONFIG=os.devnull, HELM_NO_PLUGINS="1", HELM_PLUGINS=home,
                   HELM_CONFIG_HOME=home, HELM_CACHE_HOME=home, HELM_DATA_HOME=home)
        with subprocess.Popen([executable, *args], cwd=Path(cwd), env=env, start_new_session=True,
                              stdin=subprocess.PIPE, stdout=output, stderr=subprocess.DEVNULL) as process:
            try:
                process.communicate(data, timeout=timeout)
            except subprocess.TimeoutExpired as exc:
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                process.wait()
                raise RuntimeError("Tool timeout") from exc
            if process.returncode < 0:
                raise RuntimeError("Tool terminated")
            if process.returncode and failure == "tool_unavailable":
                raise RuntimeError("Tool version unavailable")
            if process.returncode or output.tell() > limit:
                raise Stop(failure)
        output.seek(0)
        return output.read()
