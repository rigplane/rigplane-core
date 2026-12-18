"""The web server imports without pydantic (MOR-5847).

pydantic is not a runtime dependency: it drives the state-schema codegen and
the conformance tests, and the published wheel does not install it. The
server imported ``rigplane.web.state_schema`` to serialize its serial
reconnect rows, so an install without the dev extras could not import
``rigplane.web.server`` at all. Ruff's import ban (``TID251``) lists tiers,
not packages, and did not catch it; a fresh interpreter with pydantic
blocked is the gate.
"""

from __future__ import annotations

import subprocess
import sys

_SUBPROCESS_TIMEOUT = 60.0

# A ``None`` in ``sys.modules`` makes the import of that name, and of any
# module below it, raise instead of loading the package.
_IMPORT_WITH_PYDANTIC_BLOCKED = (
    "import sys\n"
    "sys.modules['pydantic'] = None\n"
    "sys.modules['pydantic_core'] = None\n"
    "import rigplane.web.server\n"
)


def test_web_server_imports_without_pydantic() -> None:
    """Nothing ``rigplane.web.server`` loads at import time needs pydantic."""
    result = subprocess.run(
        [sys.executable, "-c", _IMPORT_WITH_PYDANTIC_BLOCKED],
        capture_output=True,
        text=True,
        timeout=_SUBPROCESS_TIMEOUT,
        check=False,
    )
    assert result.returncode == 0, (
        f"importing rigplane.web.server needs pydantic (rc={result.returncode}):\n"
        f"--- stdout ---\n{result.stdout}\n"
        f"--- stderr ---\n{result.stderr}"
    )
