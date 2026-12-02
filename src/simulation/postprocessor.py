"""
DistrictGenerator output postprocessor.

Provides standalone, composable functions to discover and load semicolon-separated
*_timeseries.csv demand profiles and decentralPV/STC generation profiles, convert
power [W] to energy [kWh] at arbitrary resampling intervals or annual totals, and
load {scenario}_preprocessing_report.csv mappings.
"""

from __future__ import annotations

import glob
import logging
import math
import re
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Tuple, Union

import pandas as pd

from src.core.gis_loader import DataValidationError

# Configure module-level logger
_log = logging.getLogger(__name__)

# Standard directory and time conversion defaults
DEFAULT_DEMANDS_DIR: Path = Path("data") / "results" / "demands"
DEFAULT_GENERATION_DIR: Path = Path("data") / "results" / "generation"
HOURS_PER_YEAR: float = 8760.0
WATTS_PER_KW: float = 1000.0
DEFAULT_REFERENCE_YEAR: int = 2015

# Default demand and generation columns summarized in annual tables when present
DEFAULT_ANNUAL_ENERGY_COLUMNS: Tuple[str, ...] = (
    "elec",
    "heating",
    "dhw",
    "cooling",
    "pv",
    "stc",
)


# ------------------ Public Functions ------------------

def parse_dg_building_label(sim_label: str) -> Tuple[int, str]:
    """
    Parse a DistrictGenerator building label of the form '{dg_id}_{building}' (e.g., '0_MFH').

    Params:
        sim_label: Building label stripped of scenario prefix and '_timeseries' suffix
    Returns:
        Tuple of (dg_id_int, uppercase_archetype_str)
    Raises:
        DataValidationError: If sim_label is empty or does not match '{integer}_{archetype}'
    """
    # Check input params
    if sim_label is None or not isinstance(sim_label, str) or len(sim_label.strip()) == 0:
        _log.error("Invalid sim_label passed to parse_dg_building_label.")
        raise DataValidationError("sim_label must be a non-empty string.")

    match = re.match(r"^(\d+)_([A-Za-z]+)$", sim_label.strip())
    if match is None:
        raise DataValidationError(
            f"Label {sim_label!r} does not match expected '{{dg_id}}_{{building}}' format (e.g., '0_MFH')."
        )

    return int(match.group(1)), match.group(2).upper()


def load_building_timeseries(
    csv_path: Union[str, Path],
    generation_dir: Optional[Union[str, Path]] = None,
    reference_year: int = DEFAULT_REFERENCE_YEAR,
    sep: str = ";",
) -> pd.DataFrame:
    """
    Read one DistrictGenerator *_timeseries.csv into a numeric DataFrame indexed by DatetimeIndex.
    Optionally merges matching decentralPV_* and decentralSTC_* generation files in W.

    Params:
        csv_path: Path to a semicolon-separated *_timeseries.csv file
        generation_dir: Optional directory containing decentralPV_* / decentralSTC_* CSV files
        reference_year: Synthetic non-leap reference year for constructing the DatetimeIndex (default 2015)
        sep: CSV delimiter (default ';')
    Returns:
        DataFrame with numeric power columns in [W] and df.attrs['hours_per_step'] / df.attrs['name'] set
    Raises:
        FileNotFoundError: If csv_path does not exist
        DataValidationError: If csv_path is invalid, empty, or contains no numeric columns
    """
    # Check input params
    if csv_path is None or not isinstance(csv_path, (str, Path)) or len(str(csv_path).strip()) == 0:
        _log.error("Invalid csv_path passed to load_building_timeseries.")
        raise DataValidationError("csv_path must be a non-empty string or Path.")

    if isinstance(reference_year, bool) or not isinstance(reference_year, int) or reference_year <= 0:
        _log.error(f"Invalid reference_year={reference_year!r}.")
        raise DataValidationError("reference_year must be a positive integer.")

    path = Path(csv_path)
    if not path.exists() or not path.is_file():
        _log.error(f"Timeseries CSV file not found: {path}")
        raise FileNotFoundError(f"Timeseries CSV file not found: {path}")

    df = pd.read_csv(path, sep=sep)
    df = df.drop(columns=["timestep"], errors="ignore")
    df = df.apply(pd.to_numeric, errors="coerce").dropna(axis=1, how="all")

    if len(df) == 0 or len(df.columns) == 0:
        raise DataValidationError(f"Timeseries CSV '{path.name}' contains no numeric data.")

    # Infer timestep resolution in hours from row count (e.g., 8760 -> 1.0 h, 35040 -> 0.25 h)
    hours_per_step = HOURS_PER_YEAR / float(len(df))
    df.index = pd.date_range(
        start=f"{reference_year}-01-01",
        periods=len(df),
        freq=pd.Timedelta(hours=hours_per_step),
    )

    building_stem = path.name.replace("_timeseries.csv", "")
    df.attrs["hours_per_step"] = hours_per_step
    df.attrs["name"] = building_stem

    # Optionally attach matching PV and solar thermal generation profiles
    if generation_dir is not None:
        df = _attach_generation_profiles(df, building_stem, Path(generation_dir), sep=sep)

    return df.copy()


def aggregate_power_to_energy(
    df: pd.DataFrame,
    freq: str = "D",
    columns: Optional[Iterable[str]] = None,
) -> pd.DataFrame:
    """
    Aggregate power timeseries [W] into energy [kWh] over a pandas resampling frequency.

    Params:
        df: Power DataFrame with DatetimeIndex and df.attrs['hours_per_step']
        freq: Pandas resampling offset string (e.g., 'h', 'D', 'W', 'ME', 'YE')
        columns: Optional subset of columns to aggregate (defaults to all numeric columns)
    Returns:
        Resampled energy DataFrame in [kWh]
    Raises:
        DataValidationError: If df is invalid, missing DatetimeIndex/hours_per_step, or columns are missing
    """
    # Check input params
    if df is None or not isinstance(df, pd.DataFrame) or len(df) == 0:
        _log.error("Cannot aggregate energy: df must be a non-empty DataFrame.")
        raise DataValidationError("df must be a non-empty DataFrame.")

    if not isinstance(df.index, pd.DatetimeIndex):
        _log.error("Cannot aggregate energy: df must have a DatetimeIndex.")
        raise DataValidationError("df must have a DatetimeIndex.")

    if freq is None or not isinstance(freq, str) or len(freq.strip()) == 0:
        _log.error("Invalid resampling frequency passed to aggregate_power_to_energy.")
        raise DataValidationError("freq must be a non-empty pandas offset string.")

    hours_per_step = df.attrs.get("hours_per_step")
    if hours_per_step is None or not math.isfinite(float(hours_per_step)) or float(hours_per_step) <= 0.0:
        _log.error("df.attrs['hours_per_step'] is missing or non-positive.")
        raise DataValidationError("df.attrs['hours_per_step'] must be a finite positive float.")

    if columns is not None:
        selected = [str(col) for col in columns]
        missing = [col for col in selected if col not in df.columns]
        if len(missing) > 0:
            raise DataValidationError(f"Requested column(s) missing from DataFrame: {missing}")
        target_df = df[selected]
    else:
        target_df = df

    normalized_freq = _normalize_resample_freq(freq)
    energy_df = target_df.resample(normalized_freq).sum() * float(hours_per_step) / WATTS_PER_KW
    return energy_df.copy()


def load_district_timeseries(
    scenario: str,
    demands_dir: Union[str, Path] = DEFAULT_DEMANDS_DIR,
    generation_dir: Optional[Union[str, Path]] = DEFAULT_GENERATION_DIR,
    reference_year: int = DEFAULT_REFERENCE_YEAR,
) -> Dict[str, pd.DataFrame]:
    """
    Discover and load all {scenario}_*_timeseries.csv demand files for a DistrictGenerator scenario.

    Params:
        scenario: Scenario prefix with or without trailing underscore (e.g., 'mfh_set_1_dg' or 'mfh_set_1_dg_')
        demands_dir: Directory containing DistrictGenerator demand CSV files (default data/results/demands/)
        generation_dir: Optional directory containing decentralPV/STC CSV files (default data/results/generation/)
        reference_year: Reference non-leap year for DatetimeIndex construction
    Returns:
        Dictionary mapping building label (e.g., '0_MFH') to its timeseries DataFrame in [W]
    Raises:
        FileNotFoundError: If no matching CSV files exist in demands_dir
        DataValidationError: If scenario is invalid or zero valid building CSVs can be loaded
    """
    clean_scenario, csv_paths = _discover_scenario_csvs(scenario, Path(demands_dir))
    prefix_regex = rf"^{re.escape(clean_scenario)}_"

    # Caller-level error recovery: skip malformed individual CSVs with warning
    district: Dict[str, pd.DataFrame] = {}
    for path in csv_paths:
        raw_name = path.name.replace("_timeseries.csv", "")
        label = re.sub(prefix_regex, "", raw_name)
        try:
            district[label] = load_building_timeseries(
                csv_path=path,
                generation_dir=generation_dir,
                reference_year=reference_year,
            )
        except (DataValidationError, ValueError, OSError) as exc:
            _log.warning(f"Skipping malformed timeseries CSV '{path.name}' ({label}): {exc}")

    if len(district) == 0:
        _log.error(f"Zero valid building timeseries loaded for scenario '{clean_scenario}'.")
        raise DataValidationError(f"No valid building timeseries files found for scenario '{clean_scenario}'.")

    _log.info(f"Loaded {len(district)} building timeseries profile(s) for scenario '{clean_scenario}'.")
    return district


def summarize_district_annual_energy(
    scenario: str,
    demands_dir: Union[str, Path] = DEFAULT_DEMANDS_DIR,
    generation_dir: Optional[Union[str, Path]] = DEFAULT_GENERATION_DIR,
    energy_columns: Optional[Iterable[str]] = None,
) -> pd.DataFrame:
    """
    Aggregate annual demand and optional generation totals [kWh] per building for a scenario.

    Params:
        scenario: Scenario prefix with or without trailing underscore
        demands_dir: Directory containing *_timeseries.csv demand outputs
        generation_dir: Optional directory containing decentralPV/STC outputs
        energy_columns: Optional columns to sum (defaults to available columns in DEFAULT_ANNUAL_ENERGY_COLUMNS)
    Returns:
        DataFrame sorted by dg_id with metadata columns and '{col}_kwh' annual totals
    Raises:
        FileNotFoundError: If no matching scenario CSV files exist
        DataValidationError: If zero valid buildings with parseable labels are aggregated
    """
    district = load_district_timeseries(
        scenario=scenario,
        demands_dir=demands_dir,
        generation_dir=generation_dir,
    )

    requested_cols = (
        tuple(str(c).strip() for c in energy_columns)
        if energy_columns is not None
        else DEFAULT_ANNUAL_ENERGY_COLUMNS
    )

    records: List[Dict[str, object]] = []
    for label, df in district.items():
        try:
            dg_id, sim_building = parse_dg_building_label(label)
        except DataValidationError as exc:
            _log.warning(f"Skipping building '{label}' in annual summary: {exc}")
            continue

        hours_per_step = float(df.attrs["hours_per_step"])
        row: Dict[str, object] = {
            "dg_id": dg_id,
            "sim_building": sim_building,
            "sim_label": label,
            "timesteps": int(len(df)),
            "hours_per_step": round(hours_per_step, 4),
        }

        for col in requested_cols:
            if col in df.columns:
                total_kwh = float(df[col].sum()) * hours_per_step / WATTS_PER_KW
                if math.isfinite(total_kwh):
                    row[f"{col}_kwh"] = round(total_kwh, 3)

        records.append(row)

    if len(records) == 0:
        _log.error(f"Zero valid building annual summaries produced for scenario '{scenario}'.")
        raise DataValidationError(f"No valid building profiles matched label convention for '{scenario}'.")

    result_df = pd.DataFrame(records).sort_values("dg_id").reset_index(drop=True)
    _log.info(f"Summarized annual energy totals for {len(result_df)} building(s) in '{scenario}'.")
    return result_df


def load_preprocessing_report(
    report_path: Union[str, Path],
    sep: str = ";",
) -> pd.DataFrame:
    """
    Load and validate a {scenario}_preprocessing_report.csv mapping dg_id to gis_identifier.

    Params:
        report_path: Path to the semicolon-separated preprocessing report CSV
        sep: CSV delimiter (default ';')
    Returns:
        Validated copy of the report DataFrame with integer 'dg_id' and stripped 'gis_identifier'
    Raises:
        FileNotFoundError: If report_path does not exist
        DataValidationError: If report_path is invalid, empty, or missing required columns
    """
    # Check input params
    if report_path is None or not isinstance(report_path, (str, Path)) or len(str(report_path).strip()) == 0:
        _log.error("Invalid report_path passed to load_preprocessing_report.")
        raise DataValidationError("report_path must be a non-empty string or Path.")

    path = Path(report_path)
    if not path.exists() or not path.is_file():
        _log.error(f"Preprocessing report CSV not found: {path}")
        raise FileNotFoundError(f"Preprocessing report CSV not found: {path}")

    df = pd.read_csv(path, sep=sep)
    required_cols = {"dg_id", "gis_identifier"}
    missing = sorted(required_cols - set(df.columns))
    if len(missing) > 0:
        _log.error(f"Preprocessing report '{path.name}' missing required column(s): {missing}")
        raise DataValidationError(f"Preprocessing report missing required column(s): {missing}")

    if len(df) == 0:
        _log.error(f"Preprocessing report '{path.name}' contains 0 rows.")
        raise DataValidationError(f"Preprocessing report '{path.name}' contains 0 rows.")

    result = df.copy()
    result["dg_id"] = pd.to_numeric(result["dg_id"], errors="raise").astype(int)
    result["gis_identifier"] = result["gis_identifier"].astype(str).str.strip()
    _log.info(f"Loaded preprocessing report '{path.name}' with {len(result)} row(s).")
    return result


# ------------------ Helper Functions ------------------

def _discover_scenario_csvs(scenario: str, demands_dir: Path) -> Tuple[str, List[Path]]:
    """
    Normalize scenario prefix and discover sorted non-minutely *_timeseries.csv files.

    Params:
        scenario: Raw scenario prefix (may include trailing underscore)
        demands_dir: Directory path containing demand CSV files
    Returns:
        Tuple of (clean_scenario_name, list_of_matching_csv_paths)
    Raises:
        DataValidationError: If scenario is empty
        FileNotFoundError: If no matching CSV files are found
    """
    if scenario is None or not isinstance(scenario, str) or len(scenario.strip().rstrip("_")) == 0:
        _log.error("Invalid scenario passed to _discover_scenario_csvs.")
        raise DataValidationError("scenario must be a non-empty string.")

    clean_scenario = scenario.strip().rstrip("_")
    search_pattern = str(demands_dir / f"{clean_scenario}_*_timeseries.csv")
    csv_paths = [
        Path(p)
        for p in sorted(glob.glob(search_pattern))
        if not p.endswith("_timeseries_minutely.csv")
    ]
    if len(csv_paths) == 0:
        _log.error(f"No DistrictGenerator demand CSVs matched pattern: {search_pattern}")
        raise FileNotFoundError(f"No files matching {search_pattern}")

    return clean_scenario, csv_paths


def _attach_generation_profiles(
    df: pd.DataFrame,
    building_stem: str,
    generation_dir: Path,
    sep: str = ";",
) -> pd.DataFrame:
    """
    Attach headerless decentralPV_* and decentralSTC_* power columns [W] when present and aligned.

    Params:
        df: Loaded building demand DataFrame
        building_stem: File stem without '_timeseries.csv' (e.g., 'mfh_set_1_dg_0_MFH')
        generation_dir: Directory containing generation CSV files
        sep: CSV delimiter (default ';')
    Returns:
        DataFrame with 'pv' and/or 'stc' columns attached when valid files exist
    Raises:
        None
    """
    result = df.copy()
    for col, prefix in (("pv", "decentralPV_"), ("stc", "decentralSTC_")):
        gen_path = generation_dir / f"{prefix}{building_stem}.csv"
        if not gen_path.is_file():
            continue
        try:
            series = pd.to_numeric(
                pd.read_csv(gen_path, sep=sep, header=None).iloc[:, 0],
                errors="coerce",
            )
            if len(series) != len(result):
                _log.warning(
                    f"Skipping '{gen_path.name}': {len(series)} rows vs {len(result)} rows in demand file."
                )
                continue
            result[col] = series.to_numpy()
        except (ValueError, OSError, IndexError) as exc:
            _log.warning(f"Could not read generation file '{gen_path.name}': {exc}")

    return result

def _normalize_resample_freq(freq: str) -> str:
    """
    Resolve cross-version pandas resampling offset aliases (e.g., 'ME' <-> 'M', 'YE' <-> 'Y', 'h' <-> 'H').

    Params:
        freq: User-supplied pandas resampling frequency string
    Returns:
        Offset string accepted by the installed pandas version
    Raises:
        DataValidationError: If freq is not a valid pandas resampling offset
    """
    clean = freq.strip()
    alias_fallbacks = {
        "ME": "M",
        "M": "ME",
        "YE": "Y",
        "Y": "YE",
        "QE": "Q",
        "Q": "QE",
        "h": "H",
        "H": "h",
    }
    try:
        pd.tseries.frequencies.to_offset(clean)
        return clean
    except ValueError:
        fallback = alias_fallbacks.get(clean)
        if fallback is not None:
            try:
                pd.tseries.frequencies.to_offset(fallback)
                return fallback
            except ValueError:
                pass
        _log.error(f"Unsupported pandas resampling frequency: {freq!r}")
        raise DataValidationError(f"Unsupported pandas resampling frequency: {freq!r}")
