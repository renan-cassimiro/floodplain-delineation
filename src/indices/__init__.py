"""Topographic indices: one module per index, registered here.

An index is described by an :class:`IndexSpec`: its configuration section, the files it writes, the tools it needs,
its resumable stages, its summary and the validation of its products. The configuration, the output layout and the
pipeline only iterate over :func:`registered`; **adding an index means writing a module that defines a ``SPEC`` and
adding it to** :func:`registered` -- nothing else changes.

Directory convention: the products of an index go to ``<outputs.directory>/<index name>/``; files marked
``intermediate`` go to the shared intermediates directory.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, List, Tuple

INTERMEDIATE = "intermediate"   # file location: the shared intermediates directory
PRODUCT = "product"             # file location: the directory of the index


@dataclass(frozen=True)
class IndexSpec:
    """Everything the shared code needs to know about one index."""

    name: str                                                # also the name of its product directory
    parse_params: Callable[[Any], Any]                       # validates ``processing.<name>`` and returns its parameters
    params_to_dict: Callable[[Any], Dict[str, Any]]          # parameters -> effective configuration section
    required_hint: str                                       # parameter named when the section is missing
    files: Dict[str, Tuple[str, str]]                        # key -> (INTERMEDIATE | PRODUCT, file name)
    products: Tuple[str, ...]                                # keys of ``files`` listed as products in the summary
    tools: Callable[[Any], List[str]]                        # WhiteboxTools tools needed (parameters -> names)
    build_stages: Callable[[Any], List[Any]]                 # run context -> resumable stages
    final_stage: str                                         # stage that, once ensured, completes the index
    summarize: Callable[[Any, Dict[str, Any]], Dict[str, Any]]   # (config, stage results) -> summary section
    validate_products: Callable[[Any, Dict[str, Path], Any], Dict[str, Any]]   # (config, paths, grid) -> report
    limitations: Tuple[str, ...]


def registered() -> Dict[str, IndexSpec]:
    """The available indices, in canonical order (imported lazily: the index modules use the shared code)."""
    from . import hand, rem

    return {spec.name: spec for spec in (hand.SPEC, rem.SPEC)}
