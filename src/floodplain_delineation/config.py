"""YAML configuration loading and strict validation.

* Scientific parameters have no silent defaults; documented defaults exist only for the processing CRS
  (ESRI:102033), the target resolution (derived), the DEM resampling (bilinear), the buffer unit (meters) and
  the IDW exponent (2.0).
* ``indices`` selects what is computed; ``processing.hand`` / ``processing.rem`` are required only for a selected
  index (and validated, but not used, when present for a non-selected one).
* Unknown keys are rejected. Relative paths are resolved against the project root.
* Product folders are not configurable: HAND products go to ``<directory>/hand``, REM products to
  ``<directory>/rem``.
"""

from __future__ import annotations

import hashlib
import math
from dataclasses import asdict, dataclass
from pathlib import Path, PurePath
from typing import Any, Dict, Iterable, Mapping, Optional, Tuple

import yaml

from .common.exceptions import ConfigError, InputError
from .preparation.spatial import resolve_processing_crs

VERTICAL_UNITS = ("meters", "centimeters", "decimeters", "feet", "us_survey_feet")
BUFFER_UNITS = ("meters", "cells")
CONDITIONING_METHODS = ("breach", "fill", "breach_least_cost")
FLOW_ALGORITHMS = ("d8",)
DRAINAGE_THRESHOLD_TYPES = ("cells", "area_km2")
DEM_RESAMPLING_METHODS = ("near", "bilinear", "cubic", "cubic_spline", "lanczos")  # continuous data only

DEFAULT_PROCESSING_CRS = "ESRI:102033"  # South America Albers Equal Area Conic (ESRI authority, not EPSG)
DEFAULT_IDW_POWER = 2.0
INDICES = ("hand", "rem")
HAND_DIR = "hand"
REM_DIR = "rem"
PROJECT_ROOT = Path(__file__).resolve().parents[2]

DEFAULT_PROJECT_NAME = "potential_floodplain_delineation"


@dataclass(frozen=True)
class InputsConfig:
    """Input paths and the DEM vertical unit."""
    dem: Path
    pilot_area: Optional[Path]   # None: the whole DEM footprint is processed
    pilot_layer: Optional[str]
    vertical_units: str


@dataclass(frozen=True)
class RemConfig:
    """REM parameters (only when ``rem`` is selected)."""

    sampling_interval_pixels: int
    idw_power: float = DEFAULT_IDW_POWER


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
    """Scientific parameters of spatial preparation, hydrology and the indices."""
    buffer_distance: float
    buffer_units: str
    conditioning_method: str
    flow_algorithm: str
    drainage_threshold_type: str
    drainage_threshold_value: float
    hand_threshold: Optional[float] = None          # required iff 'hand' is selected
    crs: str = DEFAULT_PROCESSING_CRS                # processing CRS of the whole pipeline (projected)
    target_resolution: Optional[float] = None        # CRS units; None: derived from the source DEM
    dem_resampling: str = "bilinear"
    rem: Optional[RemConfig] = None                  # required iff 'rem' is selected
    breach_least_cost: Optional[BreachLeastCostConfig] = None   # required iff conditioning_method == breach_least_cost
    fill_remaining: bool = False                                # breach_least_cost only: --fill (breach, then fill what is left)


@dataclass(frozen=True)
class OutputsConfig:
    """Output base directory and intermediates folder."""
    directory: Path
    intermediates: str = "intermediate"


@dataclass(frozen=True)
class ExecutionConfig:
    """Operational options (overwrite, resume, logging, WhiteboxTools)."""
    overwrite: bool = False
    resume: bool = False                       # reuse up-to-date stages of a previous run
    verbose: bool = True
    whitebox_executable: Optional[Path] = None
    whitebox_version: Optional[str] = None     # exact WhiteboxTools version required (e.g. "2.0.0")


@dataclass(frozen=True)
class Config:
    """Validated configuration of one run."""
    project_name: str
    indices: Tuple[str, ...]
    inputs: InputsConfig
    processing: ProcessingConfig
    outputs: OutputsConfig
    execution: ExecutionConfig
    source_path: Optional[Path] = None
    source_sha256: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        """Effective configuration (defaults applied, paths resolved); loadable again by :func:`parse_config`."""
        p, ex = self.processing, self.execution
        conditioning: Dict[str, Any] = {"method": p.conditioning_method}
        if p.breach_least_cost is not None:
            conditioning["breach_least_cost"] = asdict(p.breach_least_cost)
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
        if "hand" in self.indices:
            processing["hand"] = {"threshold": p.hand_threshold}
        if "rem" in self.indices:
            processing["rem"] = asdict(p.rem)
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
            "outputs": {"directory": str(self.outputs.directory), "intermediates": self.outputs.intermediates},
            "execution": {
                "overwrite": ex.overwrite,
                "resume": ex.resume,
                "verbose": ex.verbose,
                "whitebox_executable": str(ex.whitebox_executable) if ex.whitebox_executable else None,
                "whitebox_version": ex.whitebox_version,
            },
        }


# --------------------------------------------------------------------------- #
# Validation helpers
# --------------------------------------------------------------------------- #
_MISSING = object()


def _section(
    data: Any,
    name: str,
    required: Iterable[str],
    optional: Iterable[str] = (),
) -> Mapping[str, Any]:
    """Validate that ``data`` is a mapping with known keys and all required keys."""
    if not isinstance(data, Mapping):
        raise ConfigError(
            f"Configuration section '{name}' must be a mapping (key: value pairs), "
            f"got {type(data).__name__}."
        )
    required, optional = tuple(required), tuple(optional)
    unknown = sorted(set(data) - set(required) - set(optional))
    if unknown:
        allowed = ", ".join(sorted(set(required) | set(optional)))
        raise ConfigError(
            f"Unknown parameter(s) in '{name}': {', '.join(map(str, unknown))}. "
            f"Allowed parameters: {allowed}."
        )
    missing = [k for k in required if k not in data]
    if missing:
        raise ConfigError(
            f"Missing required parameter(s) in '{name}': {', '.join(missing)}. "
            "Scientific parameters have no defaults and must be set explicitly."
        )
    return data


def _string(value: Any, name: str, *, allow_none: bool = False) -> Optional[str]:
    if value is None and allow_none:
        return None
    if not isinstance(value, str) or not value.strip():
        raise ConfigError(f"'{name}' must be a non-empty string, got {value!r}.")
    return value.strip()


def _choice(value: Any, name: str, choices: Iterable[str]) -> str:
    choices = tuple(choices)
    if not isinstance(value, str) or value.strip().lower() not in choices:
        raise ConfigError(f"'{name}' must be one of {list(choices)}, got {value!r}.")
    return value.strip().lower()


def _number(value: Any, name: str, *, minimum: float, inclusive: bool) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ConfigError(f"'{name}' must be a number, got {value!r}.")
    value = float(value)
    if not math.isfinite(value):
        raise ConfigError(f"'{name}' must be finite, got {value!r}.")
    if (value < minimum) if inclusive else (value <= minimum):
        rel = ">=" if inclusive else ">"
        raise ConfigError(f"'{name}' must be {rel} {minimum:g}, got {value:g}.")
    return value


def _boolean(value: Any, name: str) -> bool:
    if not isinstance(value, bool):
        raise ConfigError(f"'{name}' must be true or false (YAML boolean), got {value!r}.")
    return value


def _path(value: Any, name: str) -> Path:
    """Resolve a path; relative paths start at the project root."""
    path = Path(_string(value, name)).expanduser()
    return (path if path.is_absolute() else PROJECT_ROOT / path).resolve()


def _subdir(value: Any, name: str) -> str:
    """Validate a sub-directory name of the output directory."""
    text = _string(value, name)
    pure = PurePath(text)
    if pure.is_absolute() or ".." in pure.parts:
        raise ConfigError(
            f"'{name}' must be a relative directory name inside outputs.directory "
            f"(no absolute paths or '..'), got {text!r}."
        )
    if not pure.parts or pure.parts[0].lower() in (HAND_DIR, REM_DIR):
        raise ConfigError(f"'{name}' cannot be '{text}': '{HAND_DIR}' and '{REM_DIR}' are reserved for the products.")
    return text


def _indices(value: Any) -> Tuple[str, ...]:
    """Validate ``indices`` and return them in canonical order."""
    if not isinstance(value, list) or not value:
        raise ConfigError(f"'indices' must be a non-empty list with {list(INDICES)}, got {value!r}.")
    chosen = [_choice(v, "indices", INDICES) for v in value]
    if len(set(chosen)) != len(chosen):
        raise ConfigError(f"'indices' has repeated entries: {value!r}.")
    return tuple(i for i in INDICES if i in chosen)


# --------------------------------------------------------------------------- #
# Public API
# --------------------------------------------------------------------------- #
def parse_config(data: Any, *, source_path: Optional[Path] = None, source_sha256: Optional[str] = None) -> Config:
    """Validate a configuration mapping and return a :class:`Config`."""
    top = _section(data, "<root>", ("indices", "inputs", "processing", "outputs"), ("project", "execution"))
    indices = _indices(top["indices"])

    project = _section(top.get("project", {}), "project", (), ("name",))
    project_name = _string(project.get("name", DEFAULT_PROJECT_NAME), "project.name")

    inp = _section(top["inputs"], "inputs", ("dem", "pilot_area", "vertical_units"), ("pilot_layer",))
    inputs = InputsConfig(
        dem=_path(inp["dem"], "inputs.dem"),
        pilot_area=_path(inp["pilot_area"], "inputs.pilot_area") if inp["pilot_area"] is not None else None,
        pilot_layer=_string(inp.get("pilot_layer"), "inputs.pilot_layer", allow_none=True),
        vertical_units=_choice(inp["vertical_units"], "inputs.vertical_units", VERTICAL_UNITS),
    )

    proc = _section(
        top["processing"],
        "processing",
        ("buffer_distance", "conditioning", "flow", "drainage"),
        ("buffer_units", "crs", "target_resolution", "dem_resampling", "hand", "rem"),
    )
    cond = _section(
        proc["conditioning"], "processing.conditioning", ("method",), ("breach_least_cost", "fill_remaining")
    )
    cond_method = _choice(cond["method"], "processing.conditioning.method", CONDITIONING_METHODS)
    breach_lc, fill_remaining = None, False
    if cond_method == "breach_least_cost":
        if "breach_least_cost" not in cond:
            raise ConfigError(
                "'processing.conditioning.breach_least_cost' is required when the method is 'breach_least_cost' "
                "(at least 'max_distance_cells', the maximum breach path length in cells)."
            )
        bl = _section(
            cond["breach_least_cost"], "processing.conditioning.breach_least_cost", ("max_distance_cells",),
            ("max_cost", "minimize_distance", "flat_increment"),
        )
        dist = _number(bl["max_distance_cells"], "processing.conditioning.breach_least_cost.max_distance_cells",
                       minimum=1.0, inclusive=True)
        if isinstance(bl["max_distance_cells"], bool) or dist != int(dist):
            raise ConfigError(
                "'processing.conditioning.breach_least_cost.max_distance_cells' must be a positive whole number "
                f"of cells, got {bl['max_distance_cells']!r}."
            )
        max_cost = bl.get("max_cost")
        if max_cost is not None:
            max_cost = float(_number(max_cost, "processing.conditioning.breach_least_cost.max_cost", minimum=0.0, inclusive=False))
        flat_inc = bl.get("flat_increment")
        if flat_inc is not None:
            flat_inc = float(_number(flat_inc, "processing.conditioning.breach_least_cost.flat_increment", minimum=0.0, inclusive=False))
        breach_lc = BreachLeastCostConfig(
            max_distance_cells=int(dist), max_cost=max_cost,
            minimize_distance=_boolean(bl.get("minimize_distance", False), "processing.conditioning.breach_least_cost.minimize_distance"),
            flat_increment=flat_inc,
        )
        fill_remaining = _boolean(cond.get("fill_remaining", False), "processing.conditioning.fill_remaining")
    elif "breach_least_cost" in cond or "fill_remaining" in cond:
        raise ConfigError(
            "'processing.conditioning.breach_least_cost' and 'processing.conditioning.fill_remaining' only apply "
            f"to the method 'breach_least_cost' (configured method: '{cond_method}'); remove them or change the method."
        )
    flow = _section(proc["flow"], "processing.flow", ("algorithm",))
    drain = _section(proc["drainage"], "processing.drainage", ("threshold_type", "threshold_value"))
    for name in indices:
        if name not in proc:
            raise ConfigError(f"'processing.{name}' is required because '{name}' is listed in 'indices'.")
    hand_threshold = None
    if "hand" in proc:
        hand = _section(proc["hand"], "processing.hand", ("threshold",))
        hand_threshold = _number(hand["threshold"], "processing.hand.threshold", minimum=0.0, inclusive=True)

    threshold_type = _choice(drain["threshold_type"], "processing.drainage.threshold_type", DRAINAGE_THRESHOLD_TYPES)
    threshold_value = _number(drain["threshold_value"], "processing.drainage.threshold_value", minimum=0.0, inclusive=False)
    if threshold_type == "cells" and threshold_value != int(threshold_value):
        raise ConfigError(
            "'processing.drainage.threshold_value' must be a whole number of cells when "
            f"threshold_type is 'cells', got {threshold_value:g}."
        )

    crs_spec = _string(proc.get("crs", DEFAULT_PROCESSING_CRS), "processing.crs")
    try:
        resolve_processing_crs(crs_spec)  # fail early: must exist in the installed PROJ and be projected
    except InputError as exc:
        raise ConfigError(str(exc)) from exc
    target_resolution = proc.get("target_resolution")
    if target_resolution is not None:
        target_resolution = _number(target_resolution, "processing.target_resolution", minimum=0.0, inclusive=False)
    resampling = _choice(proc.get("dem_resampling", "bilinear"), "processing.dem_resampling", DEM_RESAMPLING_METHODS)

    rem = None
    if "rem" in proc:
        raw_rem = _section(proc["rem"], "processing.rem", ("sampling_interval_pixels",), ("idw_power",))
        interval = raw_rem["sampling_interval_pixels"]
        interval_f = _number(interval, "processing.rem.sampling_interval_pixels", minimum=1.0, inclusive=True)
        if interval_f != int(interval_f):
            raise ConfigError(
                f"'processing.rem.sampling_interval_pixels' must be a positive whole number of pixels, got {interval!r}."
            )
        power = _number(raw_rem.get("idw_power", DEFAULT_IDW_POWER), "processing.rem.idw_power",
                        minimum=0.0, inclusive=False)
        rem = RemConfig(sampling_interval_pixels=int(interval_f), idw_power=power)

    processing = ProcessingConfig(
        buffer_distance=_number(proc["buffer_distance"], "processing.buffer_distance", minimum=0.0, inclusive=True),
        buffer_units=_choice(proc.get("buffer_units", "meters"), "processing.buffer_units", BUFFER_UNITS),
        conditioning_method=cond_method,
        flow_algorithm=_choice(flow["algorithm"], "processing.flow.algorithm", FLOW_ALGORITHMS),
        drainage_threshold_type=threshold_type,
        drainage_threshold_value=threshold_value,
        hand_threshold=hand_threshold,
        crs=crs_spec,
        target_resolution=target_resolution,
        dem_resampling=resampling,
        rem=rem,
        breach_least_cost=breach_lc,
        fill_remaining=fill_remaining,
    )

    out = _section(top["outputs"], "outputs", ("directory",), ("intermediates",))
    outputs = OutputsConfig(
        directory=_path(out["directory"], "outputs.directory"),
        intermediates=_subdir(out.get("intermediates", "intermediate"), "outputs.intermediates"),
    )

    ex = _section(
        top.get("execution", {}), "execution", (),
        ("overwrite", "resume", "verbose", "whitebox_executable", "whitebox_version"),
    )
    wbt_exe = ex.get("whitebox_executable")
    execution = ExecutionConfig(
        overwrite=_boolean(ex.get("overwrite", False), "execution.overwrite"),
        resume=_boolean(ex.get("resume", False), "execution.resume"),
        verbose=_boolean(ex.get("verbose", True), "execution.verbose"),
        whitebox_executable=_path(wbt_exe, "execution.whitebox_executable") if wbt_exe is not None else None,
        whitebox_version=_string(ex.get("whitebox_version"), "execution.whitebox_version", allow_none=True),
    )
    if execution.overwrite and execution.resume:
        raise ConfigError(
            "'execution.overwrite' and 'execution.resume' cannot both be true: overwrite restarts from "
            "scratch, resume reuses the up-to-date results of a previous run. Choose one."
        )

    return Config(
        project_name=project_name,
        indices=indices,
        inputs=inputs,
        processing=processing,
        outputs=outputs,
        execution=execution,
        source_path=source_path,
        source_sha256=source_sha256,
    )


def load_config(path: Path | str) -> Config:
    """Read and validate a YAML configuration file."""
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
    return parse_config(
        data,
        source_path=path.resolve(),
        source_sha256=hashlib.sha256(raw_bytes).hexdigest(),
    )
