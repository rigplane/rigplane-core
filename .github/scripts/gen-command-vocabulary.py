#!/usr/bin/env python3
"""Regenerate the web command-vocabulary fixture.

Pipeline:

    ControlHandler._COMMANDS (rigplane.web.handlers.control)
        + command_descriptor(name) (rigplane.core.command_dispatch)
        + command_metadata(name) (rigplane.web.handlers.command_metadata)
        -> contracts/command-vocabulary.json

``commands`` maps every name in ``ControlHandler._COMMANDS`` to ``null``
when ``command_descriptor`` resolves no ``CommandDescriptor`` for it, else to:

* ``descriptor`` -- ``CommandDescriptor.name``;
* ``result_keys`` -- the keys ``CommandDescriptor.result`` returns
  (``result_names``, else ``argument_names``).

``metadata`` maps the same names to machine-readable command metadata for
clients (``command_metadata``; the module docstring defines each field):

* ``params`` -- ordered ``{name, kind, required}`` objects, plus
  ``forbidden_values`` or ``safe_values`` on a parameter that keys the
  transmitter for some values; ``null`` for an unclassified command;
* ``state_field`` -- the ``/api/v1/state`` path the command changes, or
  ``null``;
* ``effect_class`` -- ``read``, ``switch``, ``power``, ``radio_write`` or
  ``forbidden`` (the class of every unclassified command).

``tests/test_command_vocabulary_contract.py`` fails when this file is stale;
``frontend/src/lib/runtime/commands/__tests__/command-vocabulary-contract.isolated.test.ts``
checks ``intentSpecs`` in ``radio-intents.ts`` against it.

Usage:
    python .github/scripts/gen-command-vocabulary.py           # write the fixture
    python .github/scripts/gen-command-vocabulary.py --check   # exit 1 if stale
    python .github/scripts/gen-command-vocabulary.py --stdout  # print it only
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

# Repo layout: .github/scripts/ -> repo root; the package lives under src/.
_REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(_REPO_ROOT / "src"))

from rigplane.web.command_vocabulary import (  # noqa: E402, TID251
    build_command_vocabulary,
)

FIXTURE_PATH = _REPO_ROOT / "contracts" / "command-vocabulary.json"


def fixture_document() -> str:
    return json.dumps(build_command_vocabulary(), indent=2, sort_keys=True) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--check", action="store_true", help="exit 1 if stale")
    mode.add_argument("--stdout", action="store_true", help="print, do not write")
    args = parser.parse_args(argv)

    document = fixture_document()
    if args.stdout:
        sys.stdout.write(document)
        return 0
    if args.check:
        current = (
            FIXTURE_PATH.read_text(encoding="utf-8") if FIXTURE_PATH.exists() else ""
        )
        if current != document:
            print(
                f"{FIXTURE_PATH.relative_to(_REPO_ROOT)} is stale; run "
                "`uv run python .github/scripts/gen-command-vocabulary.py`",
                file=sys.stderr,
            )
            return 1
        return 0
    FIXTURE_PATH.write_text(document, encoding="utf-8")
    print(f"wrote {FIXTURE_PATH.relative_to(_REPO_ROOT)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
