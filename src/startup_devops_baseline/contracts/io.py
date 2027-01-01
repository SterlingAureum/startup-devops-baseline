"""Strict v1 wire formats. Schema validity alone cannot authorize a change."""
from functools import cache
import hashlib
from importlib.resources import files
import json
import math
from pathlib import Path

from jsonschema import Draft202012Validator


class Invalid(ValueError):
    """Invalid input. Never include input values in diagnostics."""


def unique(pairs):
    result = {}
    for key, value in pairs:
        if not isinstance(key, str) or key in result:
            raise Invalid()
        result[key] = value
    return result


def _finite(value):
    number = float(value)
    if not math.isfinite(number):
        raise Invalid()
    return number


def parse(data: bytes):
    try:
        return json.loads(data.decode("utf-8"), object_pairs_hook=unique,
                          parse_constant=_finite, parse_float=_finite)
    except (ValueError, RecursionError) as exc:
        raise Invalid() from exc


def read_object(path: Path) -> dict:
    if path.is_symlink() or not path.is_file():
        raise Invalid()
    with path.open("rb") as stream:
        raw = stream.read(1024 * 1024 + 1)
    if len(raw) > 1024 * 1024:
        raise Invalid()
    value = parse(raw)
    if not isinstance(value, dict):
        raise Invalid()
    return value


def canonical(value) -> bytes:
    return json.dumps(value, sort_keys=True, ensure_ascii=False, allow_nan=False,
                      separators=(",", ":")).encode("utf-8")


def digest(value) -> str:
    return "sha256:" + hashlib.sha256(canonical(value)).hexdigest()


@cache
def _schema(kind):
    data = files(__package__).joinpath(kind + ".schema.json").read_bytes()
    schema = parse(data)
    Draft202012Validator.check_schema(schema)
    return Draft202012Validator(schema)


def _check_values(obj):
    # Python's regex end anchor also matches before a trailing LF. Do not
    # normalize such identifiers or let them split a human-readable report.
    if isinstance(obj, str):
        if not obj.isprintable():
            raise Invalid()
    elif isinstance(obj, float):
        raise Invalid()
    elif isinstance(obj, (dict, list)):
        for item in obj.values() if isinstance(obj, dict) else obj:
            _check_values(item)


def validate(kind, obj):
    if kind not in ("request", "plan"):
        raise ValueError("Unsupported contract")
    if not _schema(kind).is_valid(obj):
        raise Invalid()
    _check_values(obj)
    return obj


def verify_report(data: bytes, status: int, recomputed: dict):
    """Compare one completed invocation to an independently recomputed plan."""
    report = validate("plan", parse(data))
    if (status != EXIT[report["decision"]] or canonical(report) != canonical(recomputed)
            or (report["decision"] == "ready" and report["review_digest"] != digest(report["summary"]))):
        raise Invalid()
    return report


EXIT = {"ready": 0, "noop": 0, "blocked": 3, "unknown": 4}
