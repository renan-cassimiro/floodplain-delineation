#!/usr/bin/env python
"""Single entry point: run the configured indices (HAND and/or REM) from a YAML configuration.

Usage
-----
Edit ``CONFIG_FILE`` below, or pass the configuration as the only argument::

    python scripts/run_pipeline.py                         # uses CONFIG_FILE
    python scripts/run_pipeline.py config/amazon_basin.yaml

A relative configuration path is taken from the project root, not from the current directory.
Exit status: 0 success, 1 expected failure (configuration, input, processing or output), 2 unexpected error.
"""

from __future__ import annotations

import logging
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT))

#: Configuration used when no argument is given (relative to the project root).
CONFIG_FILE = "config/example.yaml"

from src.configuration.config import load_config  # noqa: E402
from src.exceptions import FloodplainError  # noqa: E402
from src.execution.pipeline import run_pipeline  # noqa: E402


def main(argv=None) -> int:
    args = sys.argv[1:] if argv is None else list(argv)
    if len(args) > 1:
        print("usage: python scripts/run_pipeline.py [config.yaml]", file=sys.stderr)
        return 1
    config_path = args[0] if args else CONFIG_FILE
    logging.basicConfig(level=logging.INFO, format="%(asctime)s | %(levelname)-7s | %(message)s")
    try:
        run_pipeline(load_config(config_path))
    except FloodplainError as exc:
        logging.error("%s: %s", type(exc).__name__, exc)
        return 1
    except Exception as exc:  # unexpected: keep the traceback visible
        logging.exception("Unexpected error: %s", exc)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
