#!/usr/bin/env python3
"""Compatibility entry point for the Stuut cash application adapter.

The one CLI and one database live at the repository root:

  python adapter.py ingest|match|reconcile|eval|config-validate|daemon|close-dlq --customer customer-a
  database: DB_PATH (default data/adapter.sqlite)

`python src/adapter.py ...` forwards to that same CLI and state, so it accepts
the same commands and flags and never touches a second database.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = Path(__file__).resolve().parent
for entry in (str(SRC), str(ROOT)):
    if entry in sys.path:
        sys.path.remove(entry)
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(SRC))


def _load_root_cli():
    spec = importlib.util.spec_from_file_location("_cash_adapter_root_cli", ROOT / "adapter.py")
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load CLI from {ROOT / 'adapter.py'}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def main(argv: list[str] | None = None) -> int:
    return _load_root_cli().main(argv)


if __name__ == "__main__":
    raise SystemExit(main())
