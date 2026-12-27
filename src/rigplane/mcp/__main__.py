"""``python -m rigplane.mcp --url ...`` -- same entry as ``rigplane-mcp``."""

from __future__ import annotations

from .server import main

if __name__ == "__main__":
    raise SystemExit(main())
