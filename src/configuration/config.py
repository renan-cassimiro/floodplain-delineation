"""YAML configuration loading and strict validation.

Rules
-----
* Scientific parameters (indices, vertical units, buffer, conditioning method, flow algorithm, drainage threshold,
  and the HAND/REM parameters of the selected indices) are REQUIRED. No silent scientific defaults.
* Documented defaults exist for: processing CRS (``ESRI:102033``), target resolution (derived by GDAL), DEM
  resampling (``bilinear``), buffer units (``meters``), IDW exponent (``2.0``), and the operational options.
* ``indices`` selects what is computed; the ``hand`` and ``rem`` sections are required for the selected index and
  rejected for an index that is not selected (no silent ignoring).
* Unknown keys are rejected so typos never pass silently; values are never altered silently.
* Relative paths (including the configuration file given to the entry point) are resolved against the PROJECT
  ROOT, never against the current working directory, and stored as absolute paths.
* The HAND and REM products go to the sub-directories ``hand/`` and ``rem/`` of ``outputs.directory``, created
  automatically; only the directory of the shared intermediates is configurable.
"""

from __future__ import annotations

import hashlib
import math
from dataclasses import dataclass, field
from pathlib import Path, PurePath
from typing import Any, Dict, Iterable, Mapping, Optional, Tuple

import yaml

from ..exceptions import ConfigError, InputError
from ..indices import registered
from ..spatial.preprocessing import resolve_processing_crs

#: Root of the project (the directory that contains ``src/``, ``scripts/`` and ``config/``).
PROJECT_ROOT = Path(__file__).resolve().parents[2]

VERTICAL_UNITS = ("meters", "centimeters", "decimeters", "feet", "us_survey_feet")
BUFFER_UNITS = ("meters", "cells")
CONDITIONING_METHODS = ("breach", "fill", "breach_least_cost")
FLOW_ALGORITHMS = ("d8",)
DRAINAGE_THRESHOLD_TYPES = ("cells", "area_km2")
DEM_RESAMPLING_METHODS = ("near", "bilinear", "cubic", "cubic_spline", "lanczos")  # continuous data only

DEFAULT_PROCESSING_CRS = "ESRI:102033"  # South America Albers Equal Area Conic (ESRI authority, not EPSG)
DEFAULT_PROJECT_NAME = "potential_floodplain_delineation"
DEFAULT_INTERMEDIATES_DIR = "intermediate"

#: Keys removed by the refactoring, with the reason (a clear message instead of "unknown key").
_REMOVED = {
    "outputs": {
        "final": "the HAND products are written to the automatically created 'hand/' directory",
        "rem": "the REM products are written to the automatically created 'rem/' directory",
        "save_conditioned_dem": "intermediates are always kept (they back the resume); delete the folder to free space",
        "save_flow_direction": "intermediates are always kept (they back the resume); delete the folder to free space",
        "save_flow_accumulation": "intermediates are always kept (they back the resume); delete the folder to free space",
        "save_drainage_network": "intermediates are always kept (they back the resume); delete the folder to free space",
        "save_hand": "intermediates are always kept (they back the resume); delete the folder to free space",
        "save_basins": "intermediates are always kept (they back the resume); delete the folder to free space",
        "save_rem_samples": "intermediates are always kept (they back the resume); delete the folder to free space",
        "save_rem_drainage_surface": "intermediates are always kept (they back the resume); delete the folder to free space",
    },
    "processing.rem": {"enabled": "the REM is selected through the top-level 'indices' list"},
    "execution": {
        "max_procs": "the pipeline does not expose parallelism",
        "heartbeat_seconds": "progress monitoring was removed",
        "scratch_directory": "raw tool outputs are written inside the intermediates directory",
        "whitebox_version": "the installed version is recorded and checked against the tested versions",
    },
}


@dataclass(frozen=True)
class InputsConfig:
    """Input files and the vertical unit of the DEM."""

    dem: Path
    pilot_area: Optional[Path]   # None: the whole DEM footprint is processed
    pilot_layer: Optional[str]
    vertical_units: str


@dataclass(frozen=True)
class BreachLeastCostConfig:
    """Parameters of WhiteboxTools ``BreachDepressionsLeastCost`` (method ``breach_least_cost``).

    ``max_distance_cells`` is the tool's ``--dist`` (maximum search distance of a breach path, in cells) and has
    no default: it bounds how far a breach may reach and therefore how much the terrain can be modified.
    """

    max_distance_cells: int
    max_cost: Optional[float] = None           # --max_cost (None: the tool's default, unbounded)
    minimize_distance: bool = False            # --min_dist (flag): prefer shorter breach channels
    flat_increment: Optional[float] = None     # --flat_increment (None: the tool's default)


@dataclass(frozen=True)
class ProcessingConfig:
    """Scientific parameters of the processing (shared hydrology plus the sections of the selected indices)."""

    buffer_distance: float
    buffer_units: str
    conditioning_method: str
    flow_algorithm: str
    drainage_threshold_type: str
    drainage_threshold_value: float
    crs: str = DEFAULT_PROCESSING_CRS
    target_resolution: Optional[float] = None        # CRS units; None: derived from the source DEM by GDAL
    dem_resampling: str = "bilinear"
    breach_least_cost: Optional[BreachLeastCostConfig] = None   # required iff conditioning_method == breach_least_cost
    fill_remaining: bool = False                                # breach_least_cost only: fill what the breach left
    index_params: Dict[str, Any] = field(default_factory=dict)  # parameters of each SELECTED index, by index name


@dataclass(frozen=True)
class OutputsConfig:
    """Output base directory and the name of the intermediates sub-directory (``hand/`` and ``rem/`` are fixed)."""

    directory: Path
    intermediates: str = DEFAULT_INTERMEDIATES_DIR


@dataclass(frozen=True)
class ExecutionConfig:
    """Operational options (not scientific parameters)."""

    overwrite: bool = False
    resume: bool = False
    verbose: bool = True
    whitebox_executable: Optional[Path] = None


@dataclass(frozen=True)
class Config:
    """Validated, immutable configuration of one run."""

    project_name: str
    indices: Tuple[str, ...]
    inputs: InputsConfig
    processing: ProcessingConfig
    outputs: OutputsConfig
    execution: ExecutionConfig
    source_path: Optional[Path] = None
    source_sha256: Optional[str] = None
    raw: Dict[str, Any] = field(default_factory=dict)

    def selects(self, index: str) -> bool:
        """True when ``index`` is in the ``indices`` list of this run."""
        return index in self.indices

    def to_dict(self) -> Dict[str, Any]:
        """Effective configuration (validated, defaults applied, paths absolute), JSON/YAML friendly.

        It is itself a valid configuration: ``parse_config(config.to_dict()).to_dict()`` returns the same mapping.
        """
        p, o, x = self.processing, self.outputs, self.execution
        conditioning: Dict[str, Any] = {"method": p.conditioning_method}
        if p.breach_least_cost is not None:
            b = p.breach_least_cost
            conditioning["breach_least_cost"] = {
                "max_distance_cells": b.max_distance_cells, "max_cost": b.max_cost,
                "minimize_distance": b.minimize_distance, "flat_increment": b.flat_increment,
            }
            conditioning["fill_remaining"] = p.fill_remaining
        processing: Dict[str, Any] = {
            "crs": p.crs,
            "target_resolution": p.target_resolution,
            "dem_resampling": p.dem_resampling,
            "buffer_distance": p.buffer_distance,
            "buffer_units": p.buffer_units,
            "conditioning": conditioning,
            "flow": {"algorithm": p.flow_algorithm},
            "drainage": {"threshold_type": p.drainage_threshold_type, "threshold_value": p.drainage_threshold_value},
        }
        for name, spec in registered().items():
            if name in p.index_params:
                processing[name] = spec.params_to_dict(p.index_params[name])
        return {
            "project": {"name": self.project_name},
            "indices": list(self.indices),
            "inputs": {
                "dem": str(self.inputs.dem),
                "pilot_area": str(self.inputs.pilot_area) if self.inputs.pilot_area else None,
                "pilot_layer": self.inputs.pilot_layer,
                "vertical_units": self.inputs.vertical_units,
            },
            "processing": processing,
            "outputs": {"directory": str(o.directory), "intermediates": o.intermediates},
            "execution": {
                "overwrite": x.overwrite, "resume": x.resume, "verbose": x.verbose,
                "whitebox_executable": str(x.whitebox_executable) if x.whitebox_executable else None,
            },
        }


# --------------------------------------------------------------------------- #
# Validation helpers
# --------------------------------------------------------------------------- #
def check_section(data: Any, name: str, required: Iterable[str], optional: Iterable[str] = ()) -> Mapping[str, Any]:
    """Validate that ``data`` is a mapping with known keys and all required keys."""
    if not isinstance(data, Mapping):
        raise ConfigError(
            f"Configuration section '{name}' must be a mapping (key: value pairs), got {type(data).__name__}."
        )
    required, optional = tuple(required), tuple(optional)
    for key, reason in _REMOVED.get(name, {}).items():
        if key in data:
            raise ConfigError(f"'{name}.{key}' is no longer a parameter: {reason}. Remove it from the configuration.")
    unknown = sorted(set(data) - set(required) - set(optional))
    if unknown:
        allowed = ", ".join(sorted(set(required) | set(optional)))
        raise ConfigError(f"Unknown parameter(s) in '{name}': {', '.join(map(str, unknown))}. Allowed parameters: {allowed}.")
    missing = [k for k in required if k not in data]
    if missing:
        raise ConfigError(
            f"Missing required parameter(s) in '{name}': {', '.join(missing)}. "
            "Scientific parameters have no defaults and must be set explicitly."
        )
    return data


def check_string(value: Any, name: str, *, allow_none: bool = False) -> Optional[str]:
    """Non-empty string (stripped); ``None`` is accepted only with ``allow_none``."""
    if value is None and allow_none:
        return None
    if not isinstance(value, str) or not value.strip():
        raise ConfigError(f"'{name}' must be a non-empty string, got {value!r}.")
    return value.strip()


def check_choice(value: Any, name: str, choices: Iterable[str]) -> str:
    """One of ``choices`` (case-insensitive); returns it lower-cased."""
    choices = tuple(choices)
    if not isinstance(value, str) or value.strip().lower() not in choices:
        raise ConfigError(f"'{name}' must be one of {list(choices)}, got {value!r}.")
    return value.strip().lower()


def check_number(value: Any, name: str, *, minimum: float, inclusive: bool) -> float:
    """Finite real number (not a bool) above ``minimum`` (or equal to it when ``inclusive``)."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ConfigError(f"'{name}' must be a number, got {value!r}.")
    value = float(value)
    if not math.isfinite(value):
        raise ConfigError(f"'{name}' must be finite, got {value!r}.")
    if (value < minimum) if inclusive else (value <= minimum):
        raise ConfigError(f"'{name}' must be {'>=' if inclusive else '>'} {minimum:g}, got {value:g}.")
    return value


def check_whole(value: Any, name: str, *, minimum: int = 1) -> int:
    """Positive whole number (booleans and fractions are rejected)."""
    number = check_number(value, name, minimum=float(minimum), inclusive=True)
    if isinstance(value, bool) or number != int(number):
        raise ConfigError(f"'{name}' must be a whole number >= {minimum}, got {value!r}.")
    return int(number)


def check_boolean(value: Any, name: str) -> bool:
    """A YAML boolean (``true`` / ``false``); other types are rejected."""
    if not isinstance(value, bool):
        raise ConfigError(f"'{name}' must be true or false (YAML boolean), got {value!r}.")
    return value


def resolve_path(value: Any, name: str) -> Path:
    """Absolute path; a relative path is taken from the project root, not from the working directory."""
    path = Path(check_string(value, name)).expanduser()
    return (path if path.is_absolute() else PROJECT_ROOT / path).resolve()


def _subdir(value: Any, name: str) -> str:
    text = check_string(value, name)
    pure = PurePath(text)
    if pure.is_absolute() or ".." in pure.parts or len(pure.parts) != 1:
        raise ConfigError(f"'{name}' must be a single relative directory name inside outputs.directory, got {text!r}.")
    return text


def _parse_indices(value: Any) -> Tuple[str, ...]:
    available = tuple(registered())
    if not isinstance(value, list) or not value:
        raise ConfigError(f"'indices' must be a non-empty list containing {list(available)}, got {value!r}.")
    chosen = [check_choice(v, "indices[]", available) for v in value]
    if len(set(chosen)) != len(chosen):
        raise ConfigError(f"'indices' lists an index more than once: {value!r}.")
    return tuple(i for i in available if i in chosen)    # canonical (registration) order


def _parse_conditioning(data: Any) -> Tuple[str, Optional[BreachLeastCostConfig], bool]:
    cond = check_section(data, "processing.conditioning", ("method",), ("breach_least_cost", "fill_remaining"))
    method = check_choice(cond["method"], "processing.conditioning.method", CONDITIONING_METHODS)
    if method != "breach_least_cost":
        if "breach_least_cost" in cond or "fill_remaining" in cond:
            raise ConfigError(
                "'processing.conditioning.breach_least_cost' and 'processing.conditioning.fill_remaining' only apply "
                f"to the method 'breach_least_cost' (configured method: '{method}'); remove them or change the method."
            )
        return method, None, False
    if "breach_least_cost" not in cond:
        raise ConfigError(
            "'processing.conditioning.breach_least_cost' is required when the method is 'breach_least_cost' "
            "(at least 'max_distance_cells', the maximum breach path length in cells)."
        )
    name = "processing.conditioning.breach_least_cost"
    bl = check_section(cond["breach_least_cost"], name, ("max_distance_cells",), ("max_cost", "minimize_distance", "flat_increment"))
    max_cost, flat = bl.get("max_cost"), bl.get("flat_increment")
    breach = BreachLeastCostConfig(
        max_distance_cells=check_whole(bl["max_distance_cells"], f"{name}.max_distance_cells"),
        max_cost=None if max_cost is None else check_number(max_cost, f"{name}.max_cost", minimum=0.0, inclusive=False),
        minimize_distance=check_boolean(bl.get("minimize_distance", False), f"{name}.minimize_distance"),
        flat_increment=None if flat is None else check_number(flat, f"{name}.flat_increment", minimum=0.0, inclusive=False),
    )
    return method, breach, check_boolean(cond.get("fill_remaining", False), "processing.conditioning.fill_remaining")


# --------------------------------------------------------------------------- #
# Public API
# --------------------------------------------------------------------------- #
def parse_config(data: Any, *, source_path: Optional[Path] = None, source_sha256: Optional[str] = None) -> Config:
    """Validate a configuration mapping and return a :class:`Config` (raises :class:`ConfigError`)."""
    top = check_section(data, "<root>", ("indices", "inputs", "processing", "outputs"), ("project", "execution"))
    indices = _parse_indices(top["indices"])
    project = check_section(top.get("project", {}), "project", (), ("name",))
    project_name = check_string(project.get("name", DEFAULT_PROJECT_NAME), "project.name")

    inp = check_section(top["inputs"], "inputs", ("dem", "pilot_area", "vertical_units"), ("pilot_layer",))
    inputs = InputsConfig(
        dem=resolve_path(inp["dem"], "inputs.dem"),
        pilot_area=resolve_path(inp["pilot_area"], "inputs.pilot_area") if inp["pilot_area"] is not None else None,
        pilot_layer=check_string(inp.get("pilot_layer"), "inputs.pilot_layer", allow_none=True),
        vertical_units=check_choice(inp["vertical_units"], "inputs.vertical_units", VERTICAL_UNITS),
    )

    proc = check_section(
        top["processing"], "processing", ("buffer_distance", "conditioning", "flow", "drainage"),
        ("buffer_units", "crs", "target_resolution", "dem_resampling", "hand", "rem"),
    )
    method, breach, fill_remaining = _parse_conditioning(proc["conditioning"])
    flow = check_section(proc["flow"], "processing.flow", ("algorithm",))
    drain = check_section(proc["drainage"], "processing.drainage", ("threshold_type", "threshold_value"))
    threshold_type = check_choice(drain["threshold_type"], "processing.drainage.threshold_type", DRAINAGE_THRESHOLD_TYPES)
    threshold_value = check_number(drain["threshold_value"], "processing.drainage.threshold_value", minimum=0.0, inclusive=False)
    if threshold_type == "cells" and threshold_value != int(threshold_value):
        raise ConfigError(
            f"'processing.drainage.threshold_value' must be a whole number of cells when threshold_type is 'cells', got {threshold_value:g}."
        )

    crs_spec = check_string(proc.get("crs", DEFAULT_PROCESSING_CRS), "processing.crs")
    try:
        resolve_processing_crs(crs_spec)  # fail early: must exist in the installed PROJ and be projected
    except InputError as exc:
        raise ConfigError(str(exc)) from exc
    resolution = proc.get("target_resolution")
    if resolution is not None:
        resolution = check_number(resolution, "processing.target_resolution", minimum=0.0, inclusive=False)

    index_params: Dict[str, Any] = {}
    for name, spec in registered().items():   # sections are conditional on the selection, in both directions
        if name not in indices and name in proc:
            raise ConfigError(
                f"'processing.{name}' is present but '{name}' is not in 'indices' ({list(indices)}). "
                f"Add '{name}' to 'indices' or remove the section."
            )
        if name in indices:
            if name not in proc:
                raise ConfigError(
                    f"'processing.{name}' is required when '{name}' is selected in 'indices' (at least '{spec.required_hint}')."
                )
            index_params[name] = spec.parse_params(proc[name])

    processing = ProcessingConfig(
        buffer_distance=check_number(proc["buffer_distance"], "processing.buffer_distance", minimum=0.0, inclusive=True),
        buffer_units=check_choice(proc.get("buffer_units", "meters"), "processing.buffer_units", BUFFER_UNITS),
        conditioning_method=method,
        flow_algorithm=check_choice(flow["algorithm"], "processing.flow.algorithm", FLOW_ALGORITHMS),
        drainage_threshold_type=threshold_type,
        drainage_threshold_value=threshold_value,
        crs=crs_spec,
        target_resolution=resolution,
        dem_resampling=check_choice(proc.get("dem_resampling", "bilinear"), "processing.dem_resampling", DEM_RESAMPLING_METHODS),
        breach_least_cost=breach,
        fill_remaining=fill_remaining,
        index_params=index_params,
    )

    out = check_section(top["outputs"], "outputs", ("directory",), ("intermediates",))
    intermediates = _subdir(out.get("intermediates", DEFAULT_INTERMEDIATES_DIR), "outputs.intermediates")
    if intermediates in registered():
        raise ConfigError(
            f"'outputs.intermediates' cannot be '{intermediates}': the directories {sorted(registered())} are reserved "
            "for the products of the indices."
        )
    outputs = OutputsConfig(directory=resolve_path(out["directory"], "outputs.directory"), intermediates=intermediates)

    ex = check_section(top.get("execution", {}), "execution", (), ("overwrite", "resume", "verbose", "whitebox_executable"))
    exe = ex.get("whitebox_executable")
    execution = ExecutionConfig(
        overwrite=check_boolean(ex.get("overwrite", False), "execution.overwrite"),
        resume=check_boolean(ex.get("resume", False), "execution.resume"),
        verbose=check_boolean(ex.get("verbose", True), "execution.verbose"),
        whitebox_executable=resolve_path(exe, "execution.whitebox_executable") if exe is not None else None,
    )
    if execution.overwrite and execution.resume:
        raise ConfigError(
            "'execution.overwrite' and 'execution.resume' cannot both be true: overwrite restarts from scratch, "
            "resume reuses the up-to-date results of a previous run. Choose one."
        )

    return Config(
        project_name=project_name, indices=indices, inputs=inputs, processing=processing, outputs=outputs,
        execution=execution, source_path=source_path, source_sha256=source_sha256, raw=dict(data),
    )


def load_config(path: Path | str) -> Config:
    """Read and validate a YAML configuration file (a relative path is taken from the project root)."""
    path = Path(path).expanduser()
    if not path.is_absolute():
        path = PROJECT_ROOT / path
    if not path.is_file():
        raise ConfigError(f"Configuration file not found: {path}")
    try:
        raw_bytes = path.read_bytes()
        data = yaml.safe_load(raw_bytes.decode("utf-8"))
    except yaml.YAMLError as exc:
        raise ConfigError(f"Invalid YAML syntax in {path}: {exc}") from exc
    except (OSError, UnicodeDecodeError) as exc:
        raise ConfigError(f"Cannot read configuration file {path}: {exc}") from exc
    if data is None:
        raise ConfigError(f"Configuration file {path} is empty.")
    return parse_config(data, source_path=path.resolve(), source_sha256=hashlib.sha256(raw_bytes).hexdigest())
