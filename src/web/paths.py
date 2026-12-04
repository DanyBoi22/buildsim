"""
Workspace directory management, safe path resolution, and artifact discovery
utilities for the FastAPI web layer.
"""

from __future__ import annotations

import logging
import re
from pathlib import Path
from typing import Dict, List, Optional, Set, Union

from src.core.gis_loader import DataValidationError

# Configure module-level logger
_log = logging.getLogger(__name__)

# Supported GIS, XML, and configuration file extensions for upload and discovery
ALLOWED_GIS_EXTENSIONS: Set[str] = {
    ".parquet",
    ".pq",
    ".geoparquet",
    ".geojson",
    ".json",
    ".gpkg",
    ".shp",
    ".gml",
    ".fgb",
    ".kml",
}
SPATIAL_INSPECT_EXTENSIONS: Set[str] = (ALLOWED_GIS_EXTENSIONS - {".json"}) | {".xml"}
ALLOWED_UPLOAD_EXTENSIONS: Set[str] = ALLOWED_GIS_EXTENSIONS | {".xml", ".csv", ".env"}

# Ignored directory names when recursively discovering workspace artifacts
_IGNORED_DIR_NAMES: Set[str] = {"__pycache__", ".ipynb_checkpoints", ".git"}

# Logical workspace subdirectories relative to project root
WORKSPACE_SUBDIRS: Dict[str, Path] = {
    "raw": Path("data") / "raw",
    "filtered_gis": Path("data") / "interim" / "filtered_gis",
    "profiles": Path("data") / "interim" / "profiles",
    "scenarios": Path("data") / "interim" / "scenarios",
    "demands": Path("data") / "results" / "demands",
    "generation": Path("data") / "results" / "generation",
    "evaluations": Path("data") / "results" / "evaluations",
}


# ------------------ Public Functions ------------------

def resolve_project_root(explicit_root: Optional[Union[str, Path]] = None) -> Path:
    """
    Resolve the repository root directory containing src/ and data/.

    Params:
        explicit_root: Optional explicit root directory override
    Returns:
        Resolved absolute Path to the project root
    Raises:
        DataValidationError: If explicit_root is provided as an empty string
    """
    if explicit_root is not None:
        if isinstance(explicit_root, str) and len(explicit_root.strip()) == 0:
            raise DataValidationError("explicit_root cannot be an empty string.")
        return Path(explicit_root).expanduser().resolve()

    # Default to repository root two levels above src/web/paths.py
    return Path(__file__).resolve().parent.parent.parent


def ensure_data_directories(project_root: Path) -> Dict[str, Path]:
    """
    Ensure all standard raw, interim, and results directories exist under project_root.

    Params:
        project_root: Absolute Path to the project root
    Returns:
        Dictionary mapping logical folder names to resolved absolute Path objects
    Raises:
        DataValidationError: If project_root is None
    """
    if project_root is None:
        raise DataValidationError("project_root cannot be None.")

    root = Path(project_root).expanduser().resolve()
    resolved_dirs: Dict[str, Path] = {}
    for key, rel_path in WORKSPACE_SUBDIRS.items():
        target = (root / rel_path).resolve()
        target.mkdir(parents=True, exist_ok=True)
        resolved_dirs[key] = target

    return resolved_dirs


def sanitize_filename(raw_name: str) -> str:
    """
    Sanitize an uploaded or user-supplied filename to prevent path traversal and invalid characters.

    Params:
        raw_name: Raw filename string from HTTP form or multipart upload
    Returns:
        Clean basename string containing only safe filename characters
    Raises:
        DataValidationError: If raw_name is empty or resolves to an unsafe filename
    """
    if raw_name is None or not isinstance(raw_name, str) or len(raw_name.strip()) == 0:
        raise DataValidationError("Filename must be a non-empty string.")

    basename = Path(raw_name.strip()).name
    if basename in {"", ".", ".."}:
        raise DataValidationError(f"Unsafe filename provided: {raw_name!r}")

    sanitized = re.sub(r"[^A-Za-z0-9._-]", "_", basename)
    if len(sanitized.strip("._")) == 0:
        raise DataValidationError(f"Filename contains no valid alphanumeric characters: {raw_name!r}")

    return sanitized


def resolve_safe_data_path(
    project_root: Path,
    relative_path: Union[str, Path],
    must_exist: bool = True,
) -> Path:
    """
    Resolve a user-supplied path strictly inside project_root/data to block directory traversal.

    Params:
        project_root: Absolute project root Path
        relative_path: Path relative to project_root (e.g., 'data/raw/buildings_unified.parquet')
        must_exist: If True, raise FileNotFoundError when the target file does not exist
    Returns:
        Resolved absolute Path guaranteed to reside under project_root/data
    Raises:
        DataValidationError: If relative_path is empty or escapes project_root/data
        FileNotFoundError: If must_exist is True and the file is missing
    """
    if relative_path is None or len(str(relative_path).strip()) == 0:
        raise DataValidationError("relative_path must be a non-empty path string.")

    root = Path(project_root).expanduser().resolve()
    data_root = (root / "data").resolve()
    raw_path = Path(str(relative_path).strip())

    candidate = raw_path.resolve() if raw_path.is_absolute() else (root / raw_path).resolve()

    # Enforce strict containment inside data_root
    try:
        candidate.relative_to(data_root)
    except ValueError as exc:
        _log.error(f"Blocked path outside workspace data directory: {relative_path!r}")
        raise DataValidationError(
            f"Access denied: path {str(relative_path)!r} must reside inside the data/ directory."
        ) from exc

    if must_exist and not candidate.is_file():
        raise FileNotFoundError(f"Workspace file not found: {relative_path}")

    return candidate


def list_workspace_artifacts(project_root: Path) -> Dict[str, List[Dict[str, object]]]:
    """
    Discover available raw, interim, inspectable, profile, scenario, simulation, and evaluation files.

    Params:
        project_root: Absolute project root Path
    Returns:
        Dictionary keyed by logical category with sorted file metadata lists
    Raises:
        DataValidationError: If project_root is invalid
    """
    dirs = ensure_data_directories(project_root)
    root = Path(project_root).expanduser().resolve()
    data_root = (root / "data").resolve()

    # Scan raw and filtered GIS folders recursively so nested dataset subfolders are discovered
    raw_gis = _scan_files(dirs["raw"], root, ALLOWED_GIS_EXTENSIONS, recursive=True)
    raw_env = _scan_files(dirs["raw"], root, {".env"}, include_dot_env_prefix=True, recursive=True)
    filtered_gis = _scan_files(dirs["filtered_gis"], root, ALLOWED_GIS_EXTENSIONS | {".csv"}, recursive=True)
    profiles = _scan_files(dirs["profiles"], root, {".json"})

    # Discover every Parquet, GeoDataFrame vector file, or XML saved anywhere inside data/
    inspectable_gis = _discover_inspectable_data_files(data_root, root, raw_gis, filtered_gis)

    # Exclude sidecar preprocessing reports from primary scenario list
    scenarios = [
        item
        for item in _scan_files(dirs["scenarios"], root, {".csv"})
        if not str(item["name"]).endswith("_preprocessing_report.csv")
    ]
    reports = [
        item
        for item in _scan_files(dirs["scenarios"], root, {".csv"})
        if str(item["name"]).endswith("_preprocessing_report.csv")
    ]
    evaluations = _scan_files(dirs["evaluations"], root, {".csv", ".json", ".png"})
    simulated = discover_simulated_scenarios(dirs["demands"], dirs["scenarios"], dirs["evaluations"])

    return {
        "raw_gis": raw_gis,
        "env_files": raw_env,
        "filtered_gis": filtered_gis,
        "inspectable_gis": inspectable_gis,
        "profiles": profiles,
        "scenarios": scenarios,
        "reports": reports,
        "simulated_scenarios": simulated,
        "evaluations": evaluations,
    }


def discover_simulated_scenarios(
    demands_dir: Path,
    scenarios_dir: Path,
    evaluations_dir: Path,
) -> List[Dict[str, object]]:
    """
    Group *_timeseries.csv demand outputs by scenario prefix and check companion reports/summaries.

    Params:
        demands_dir: Path to data/results/demands/
        scenarios_dir: Path to data/interim/scenarios/
        evaluations_dir: Path to data/results/evaluations/
    Returns:
        Sorted list of simulated scenario metadata dictionaries
    Raises:
        None
    """
    if not demands_dir.is_dir():
        return []

    scenario_counts: Dict[str, int] = {}
    label_pattern = re.compile(r"^(.+)_(\d+)_([A-Za-z]+)_timeseries\.csv$")

    for path in sorted(demands_dir.glob("*_timeseries.csv")):
        if path.name.endswith("_timeseries_minutely.csv"):
            continue
        match = label_pattern.match(path.name)
        if match is None:
            continue
        scen_name = match.group(1)
        scenario_counts[scen_name] = scenario_counts.get(scen_name, 0) + 1

    items: List[Dict[str, object]] = []
    for scen_name in sorted(scenario_counts.keys()):
        report_path = scenarios_dir / f"{scen_name}_preprocessing_report.csv"
        sim_summary_path = evaluations_dir / f"{scen_name}_sim_summary.json"
        eval_csv_path = evaluations_dir / f"{scen_name}_elec_comparison.csv"
        items.append(
            {
                "scenario_name": scen_name,
                "building_files": scenario_counts[scen_name],
                "has_report": report_path.is_file(),
                "has_sim_summary": sim_summary_path.is_file(),
                "has_evaluation": eval_csv_path.is_file(),
            }
        )

    return items


# ------------------ Helper Functions ------------------

def _discover_inspectable_data_files(
    data_root: Path,
    project_root: Path,
    raw_gis: List[Dict[str, object]],
    filtered_gis: List[Dict[str, object]],
) -> List[Dict[str, object]]:
    """
    Collect all Parquet, vector GIS, XML, and filtered tabular files anywhere inside data/.

    Params:
        data_root: Resolved Path to project_root/data
        project_root: Resolved Path to repository root
        raw_gis: Already discovered raw GIS files under data/raw/
        filtered_gis: Already discovered filtered GIS/CSV files under data/interim/filtered_gis/
    Returns:
        Deduplicated list of file metadata dictionaries sorted by relative path
    Raises:
        None
    """
    all_spatial_and_xml = _scan_files(
        data_root,
        project_root,
        SPATIAL_INSPECT_EXTENSIONS,
        recursive=True,
    )

    by_rel_path: Dict[str, Dict[str, object]] = {}
    for entry in all_spatial_and_xml + raw_gis + filtered_gis:
        rel = str(entry["rel_path"])
        by_rel_path[rel] = entry

    return [by_rel_path[key] for key in sorted(by_rel_path.keys())]


def _scan_files(
    folder: Path,
    project_root: Path,
    allowed_suffixes: Set[str],
    include_dot_env_prefix: bool = False,
    recursive: bool = False,
) -> List[Dict[str, object]]:
    """
    Scan a workspace folder (optionally recursively) and return sorted file metadata dictionaries.

    Params:
        folder: Directory Path to scan
        project_root: Project root Path for computing portable POSIX relative paths
        allowed_suffixes: Set of lowercase file suffixes to include
        include_dot_env_prefix: If True, also include DistrictGenerator '.env.CONFIG.*' files
        recursive: If True, descend into nested subdirectories
    Returns:
        List of file metadata dictionaries ('name', 'rel_path', 'size_kb')
    Raises:
        None
    """
    if not folder.is_dir():
        return []

    iterator = folder.rglob("*") if recursive else folder.iterdir()
    records: List[Dict[str, object]] = []

    for path in iterator:
        if not path.is_file() or path.name == ".gitkeep":
            continue
        if any(part in _IGNORED_DIR_NAMES for part in path.parts):
            continue

        is_allowed = path.suffix.lower() in allowed_suffixes or (
            include_dot_env_prefix and path.name.startswith(".env")
        )
        if not is_allowed:
            continue

        try:
            rel_posix = path.resolve().relative_to(project_root).as_posix()
        except ValueError:
            try:
                rel_posix = path.relative_to(project_root).as_posix()
            except ValueError:
                _log.warning(f"Skipping file outside project_root: {path}")
                continue

        records.append(
            {
                "name": path.name,
                "rel_path": rel_posix,
                "size_kb": round(path.stat().st_size / 1024.0, 2),
            }
        )

    return sorted(records, key=lambda item: str(item["rel_path"]))
