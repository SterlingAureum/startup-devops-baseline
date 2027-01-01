"""Verify the installed distribution before running the independent test modules."""
from importlib import resources
import re
from pathlib import Path
import json
import subprocess
import sys
import unittest
from zipfile import ZipFile

from jsonschema import Draft202012Validator

HERE = Path(__file__).resolve().parent
PACKAGE = "startup_devops_baseline"


def check_package(wheel, executable):
    with ZipFile(wheel) as archive:
        entries = archive.namelist()
        if len(entries) != len(set(entries)):
            raise RuntimeError("Duplicate wheel member")
        installed = resources.files(PACKAGE)
        if any(not (p.startswith(PACKAGE+"/") or p.split("/")[0].endswith(".dist-info")) for p in entries):
            raise RuntimeError("Unexpected wheel members")
        source = HERE.parents[1]/"src"
        expected = {p.relative_to(source).as_posix() for p in (source/PACKAGE).rglob("*.py")}
        if {p for p in entries if p.endswith(".py")} != expected or not expected:
            raise RuntimeError("Wheel module set differs from selected source")
        for path in entries:
            if path.endswith(".py"):
                if archive.read(path) != (source/path).read_bytes():
                    raise RuntimeError("Packaged code differs: "+path)
                if installed.joinpath(path.split("/", 1)[1]).read_bytes() != archive.read(path):
                    raise RuntimeError("Installed module differs from selected wheel: " + path)
                compile(archive.read(path), path, "exec")
            if path.startswith(PACKAGE+"/") and not (
                    path.endswith(".py") or path in (
                    PACKAGE+"/contracts/request.schema.json", PACKAGE+"/contracts/plan.schema.json")):
                raise RuntimeError("Unexpected package data: "+path)
        for n in ("request", "plan"):
            file = n+".schema.json"
            payload = resources.files(PACKAGE+".contracts").joinpath(file).read_bytes()
            if not (payload == archive.read(PACKAGE+"/contracts/"+file) ==
                    (source/PACKAGE/"contracts"/file).read_bytes()):
                raise RuntimeError("Schema in installed package differs from candidate wheel")
            Draft202012Validator.check_schema(json.loads(payload))
    loaded = sys.modules[PACKAGE]
    if not Path(loaded.__file__).resolve().is_relative_to(Path(sys.prefix).resolve()):
        raise RuntimeError("Testing a non-installed copy")
    for command in ([executable], [sys.executable, "-I", "-m", PACKAGE]):
        for topic in ("inspect", "plan"):
            response = subprocess.run([*command, topic, "--help"], capture_output=True, text=True, timeout=15)
            if response.returncode or topic not in response.stdout:
                raise RuntimeError("Entry point not ready: "+topic)


def run_tests(root):
    suites = unittest.TestSuite()
    required = {"check_"+t+".py" for t in ("contracts", "inspect", "plan", "isolation")}
    files = {f.name for f in root.glob("check_*.py") if f.is_file()}
    if required - files:
        raise RuntimeError("Missing suite: "+str(sorted(required-files)))
    for name in sorted(files):
        suite = unittest.TestLoader().discover(str(root), pattern=name)
        if not suite.countTestCases():
            raise RuntimeError("Empty suite: "+name)
        suites.addTests(suite)
    def case_ids(suite):
        for test in suite:
            if isinstance(test, unittest.TestSuite):
                yield from case_ids(test)
            else:
                yield test.id()

    expected = ({f"L{i:02d}" for i in range(1, 7)} | {f"D{i:02d}" for i in range(1, 20)}
                | {"F01", "P01", "P04", "P08"})
    cases = [match[1] for name in case_ids(suites)
             if (match := re.search(r"\.test_([LDFP]\d\d)_", name))]
    if sorted(cases) != sorted(expected):
        raise RuntimeError("Missing or duplicate I1 request coverage")
    result = unittest.TextTestRunner(verbosity=2).run(suites)
    if (not result.wasSuccessful() or result.skipped or result.expectedFailures or
            not result.testsRun):
        raise RuntimeError("I1 suite incomplete or failed")


if __name__ == "__main__":
    if not __debug__:
        raise SystemExit("Do not disable assertions")
    sys.path.insert(0, str(HERE))
    from offline import offline
    offline()
    check_package(Path(sys.argv[1]), sys.argv[2])
    run_tests(HERE)
