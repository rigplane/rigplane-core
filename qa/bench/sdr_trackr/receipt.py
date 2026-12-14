"""Append one bench result per invocation to a JSON Lines receipt."""
import datetime
import importlib.metadata
import json
import platform
import sys
import uuid


def append(path, result):
    versions = {"python": platform.python_version()}
    for name in ("numpy", "liquid-dsp"):
        try:
            versions[name] = importlib.metadata.version(name)
        except importlib.metadata.PackageNotFoundError:
            versions[name] = None
    record = {"run_id": str(uuid.uuid4()), "utc_time": datetime.datetime.now(datetime.timezone.utc).isoformat(),
              "host": platform.node(), "command_line": sys.argv, "versions": versions, "result": result}
    with open(path, "a", encoding="utf-8") as output:
        output.write(json.dumps(record, default=str, allow_nan=False) + "\n")


def argument(parser):
    parser.add_argument("--receipt", default="./receipt-trackR.jsonl")
