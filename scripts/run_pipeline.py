#!/usr/bin/env python
"""Single entry point of the pipeline.

IDE: edit ``CONFIG_PATH`` and run this file.
Terminal: ``python scripts/run_pipeline.py [config.yaml]`` (the path replaces ``CONFIG_PATH``).
Relative paths are resolved against the project root.
"""

from __future__ import annotations

import logging
import sys
from pathlib import Path

CONFIG_PATH = "config/example.yaml"

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from floodplain_delineation.config import load_config  # noqa: E402
from floodplain_delineation.common.exceptions import FloodplainError  # noqa: E402
from floodplain_delineation.pipeline import run_pipeline  # noqa: E402


def main(config_path: str = CONFIG_PATH) -> int:
    """Run one configuration. Exit status: 0 success, 1 expected failure (others raise)."""
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    try:
        run_pipeline(load_config(config_path))
    except FloodplainError as exc:
        logging.error("%s: %s", type(exc).__name__, exc)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main(*sys.argv[1:2]))
