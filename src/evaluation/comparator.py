"""
Real-world vs. DistrictGenerator electricity benchmarking and GIS filtering utilities.

Provides independent, composable functions to filter unified ALKIS GeoParquet
datasets, persist intermediate GIS subsets, link DistrictGenerator annual outputs
via {scenario}_preprocessing_report.csv, and compute validated
EvaluationSummaryContract error metrics.
"""

from __future__ import annotations

import logging
import math
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Set, Tuple, Union

import geopandas as gpd
import numpy as np
import pandas as pd
from shapely.geometry import Polygon

from src.core.constants import (
    CRS_WGS84,
    MINIMUM_GDF_COLUMNS,
    RESIDENTIAL_TABULA_ARCHETYPES,
    WOHNGEBAEUDE_CODES,
)
from src.core.contracts import EvaluationSummaryContract
from src.core.gis_loader import (
    ALKISDataLoader,
    DataFilterConfig,
    DataValidationError,
    annotate_tabula_columns,
)
from src.simulation.postprocessor import (
    DEFAULT_DEMANDS_DIR,
    DEFAULT_GENERATION_DIR,
    load_preprocessing_report,
    summarize_district_annual_energy,
)

# Configure module-level logger
_log = logging.getLogger(__name__)

# Default directory for persisted evaluation tables and JSON summaries
DEFAULT_EVALUATIONS_DIR: Path = Path("data") / "results" / "evaluations"


# ------------------ Public Functions ------------------

# ------ independent GIS filtering and intermediate export ------

def load_residential_with_electricity(
    source: Union[str, Path, gpd.GeoDataFrame],
    elec_col: str = "elec_value",
    extra_columns: Optional[Iterable[str]] = None,
    allowed_function_codes: Optional[Set[int]] = None,
    border_polygon: Optional[Union[Polygon, List[Tuple[float, float]]]] = None,
    border_crs: str = CRS_WGS84,
    drop_incomplete_rows: bool = True,
) -> Tuple[gpd.GeoDataFrame, int]:
    """
    Load unified ALKIS GIS data via ALKISDataLoader retaining minimal fields plus electricity column(s).

    Params:
        source: Parquet/GIS file path or in-memory GeoDataFrame
        elec_col: Column name containing real-world yearly electricity consumption
        extra_columns: Optional iterable of additional columns to retain (e.g., ['elec_high_confidence'])
        allowed_function_codes: Allowed ALKIS function codes (defaults to WOHNGEBAEUDE_CODES)
        border_polygon: Optional Shapely Polygon or coordinate list for spatial clipping
        border_crs: CRS string of border_polygon (default 'EPSG:4326')
        drop_incomplete_rows: Whether to drop rows with null values in retained keep_columns
    Returns:
        Tuple of (filtered_gdf, initial_row_count)
    Raises:
        DataLoadError: If the source file cannot be read
        DataValidationError: If parameters, required columns, or filtered results are invalid
    """
    # Check input params
    if elec_col is None or not isinstance(elec_col, str) or len(elec_col.strip()) == 0:
        _log.error("Invalid elec_col: must be a non-empty string.")
        raise DataValidationError("elec_col must be a non-empty string.")

    keep_cols: Set[str] = set(MINIMUM_GDF_COLUMNS) | {elec_col.strip()}
    if extra_columns is not None:
        for col in extra_columns:
            if not isinstance(col, str) or len(col.strip()) == 0:
                _log.error(f"Invalid column name in extra_columns: {col!r}")
                raise DataValidationError("All entries in extra_columns must be non-empty strings.")
            keep_cols.add(col.strip())

    active_codes = (
        set(WOHNGEBAEUDE_CODES)
        if allowed_function_codes is None
        else set(allowed_function_codes)
    )

    filter_cfg = DataFilterConfig(
        keep_columns=sorted(keep_cols),
        allowed_function_codes=active_codes,
        drop_incomplete_rows=drop_incomplete_rows,
    )
    loader = ALKISDataLoader(filter_config=filter_cfg)
    filtered_gdf, _, initial_count = loader.load(
        source=source,
        border_polygon=border_polygon,
        border_crs=border_crs,
    )
    return filtered_gdf.copy(), initial_count


def filter_valid_electricity(
    gdf: gpd.GeoDataFrame,
    elec_col: str = "elec_value",
    elec_unit_to_kwh: float = 1.0,
    only_high_confidence: bool = False,
    elec_conf_col: str = "elec_high_confidence",
    output_col: str = "real_elec_kwh",
) -> gpd.GeoDataFrame:
    """
    Filter a GIS GeoDataFrame to positive finite electricity records and convert values to kWh/year.

    Params:
        gdf: Input GeoDataFrame containing elec_col
        elec_col: Column name containing real-world yearly electricity consumption
        elec_unit_to_kwh: Positive multiplier converting elec_col into kWh/year (use 1000.0 for MWh/year)
        only_high_confidence: If True, retain only rows where elec_conf_col evaluates to True
        elec_conf_col: Boolean confidence column name used when only_high_confidence is True
        output_col: Destination column name for electricity values in kWh/year
    Returns:
        Filtered copy of the GeoDataFrame with output_col added
    Raises:
        DataValidationError: If inputs are invalid, required columns are missing, or 0 rows remain
    """
    # Check input params
    if gdf is None or not isinstance(gdf, gpd.GeoDataFrame) or len(gdf) == 0:
        _log.error("Cannot filter electricity: gdf must be a non-empty GeoDataFrame.")
        raise DataValidationError("gdf must be a non-empty GeoDataFrame.")

    if elec_col not in gdf.columns:
        _log.error(f"Missing electricity column '{elec_col}' in GeoDataFrame.")
        raise DataValidationError(f"Missing required column: '{elec_col}'.")

    try:
        multiplier = float(elec_unit_to_kwh)
    except (TypeError, ValueError) as exc:
        raise DataValidationError("elec_unit_to_kwh must be a finite positive number.") from exc

    if not math.isfinite(multiplier) or multiplier <= 0.0:
        _log.error(f"Invalid elec_unit_to_kwh: {elec_unit_to_kwh}")
        raise DataValidationError("elec_unit_to_kwh must be a finite positive number.")

    if only_high_confidence and elec_conf_col not in gdf.columns:
        _log.error(f"Missing confidence column '{elec_conf_col}' in GeoDataFrame.")
        raise DataValidationError(f"Missing required column: '{elec_conf_col}'.")

    # Coerce electricity column and retain finite positive values
    df = gdf.copy()
    df[elec_col] = pd.to_numeric(df[elec_col], errors="coerce")
    valid_mask = df[elec_col].notna() & np.isfinite(df[elec_col]) & (df[elec_col] > 0.0)
    df = df[valid_mask].copy()

    if only_high_confidence:
        df = df[df[elec_conf_col].astype(bool)].copy()

    if len(df) == 0:
        _log.error(f"No buildings remained with valid positive values in '{elec_col}'.")
        raise DataValidationError(f"No buildings remained with valid positive values in '{elec_col}'.")

    df[output_col] = df[elec_col] * multiplier
    _log.info(f"Electricity filter retained {len(df)} / {len(gdf)} building(s).")
    return df.reset_index(drop=True)


def filter_by_tabula_archetype(
    gdf: gpd.GeoDataFrame,
    target_archetypes: Union[str, Iterable[str]] = "MFH",
    area_thresholds: Optional[Dict[str, float]] = None,
) -> gpd.GeoDataFrame:
    """
    Annotate TABULA archetype and epoch via src.core.gis_loader.annotate_tabula_columns and filter by archetype(s).

    Params:
        gdf: Filtered residential GeoDataFrame containing gebaeudefunktion, baujahr, grundflaeche, geometry
        target_archetypes: Single archetype string (e.g., 'MFH') or iterable of archetype strings
        area_thresholds: Optional dictionary overriding ARCHETYPE_AREA_THRESHOLDS
    Returns:
        Annotated and filtered copy of the GeoDataFrame
    Raises:
        DataValidationError: If inputs are invalid, archetypes are unrecognized, or 0 rows match
    """
    # Check input params
    if gdf is None or not isinstance(gdf, gpd.GeoDataFrame) or len(gdf) == 0:
        _log.error("Cannot filter by archetype: gdf must be a non-empty GeoDataFrame.")
        raise DataValidationError("gdf must be a non-empty GeoDataFrame.")

    raw_targets = [target_archetypes] if isinstance(target_archetypes, str) else list(target_archetypes)
    clean_targets: Set[str] = {str(item).strip().upper() for item in raw_targets if str(item).strip()}
    if len(clean_targets) == 0:
        _log.error("target_archetypes cannot be empty.")
        raise DataValidationError("target_archetypes must contain at least one archetype string.")

    invalid_targets = clean_targets - RESIDENTIAL_TABULA_ARCHETYPES
    if len(invalid_targets) > 0:
        _log.error(f"Unsupported residential archetype(s): {sorted(invalid_targets)}")
        raise DataValidationError(
            f"Unsupported residential archetype(s): {sorted(invalid_targets)}. "
            f"Expected subset of {sorted(RESIDENTIAL_TABULA_ARCHETYPES)}."
        )

    # Annotate TABULA columns via shared helper and subset
    annotated_gdf = annotate_tabula_columns(gdf, thresholds=area_thresholds)
    filtered_gdf = annotated_gdf[annotated_gdf["tabula_archetype"].isin(clean_targets)].copy()

    if len(filtered_gdf) == 0:
        _log.error(f"No buildings matched target archetype(s) {sorted(clean_targets)}.")
        raise DataValidationError(f"No buildings matched target archetype(s) {sorted(clean_targets)}.")

    _log.info(
        f"Archetype filter {sorted(clean_targets)} retained {len(filtered_gdf)} / {len(annotated_gdf)} building(s)."
    )
    return filtered_gdf.reset_index(drop=True)


def save_intermediate_data(
    df: Union[gpd.GeoDataFrame, pd.DataFrame],
    output_path: Union[str, Path],
) -> Path:
    """
    Save an intermediate filtered GeoDataFrame or DataFrame to Parquet, GeoJSON, GPKG, or CSV.

    Params:
        df: Non-empty GeoDataFrame or DataFrame to persist
        output_path: Destination file path (.parquet, .geojson, .gpkg, or .csv)
    Returns:
        Resolved Path of the written file
    Raises:
        DataValidationError: If df is empty, output_path is invalid, or file extension is unsupported
    """
    # Check input params
    if df is None or not isinstance(df, pd.DataFrame) or len(df) == 0:
        _log.error("Cannot save intermediate data: df must be a non-empty DataFrame.")
        raise DataValidationError("df must be a non-empty DataFrame or GeoDataFrame.")

    if output_path is None or not isinstance(output_path, (str, Path)) or len(str(output_path).strip()) == 0:
        _log.error("Invalid output_path passed to save_intermediate_data.")
        raise DataValidationError("output_path must be a non-empty string or Path.")

    resolved = Path(output_path).expanduser().resolve()
    suffix = resolved.suffix.lower()
    allowed_suffixes = {".parquet", ".geojson", ".gpkg", ".csv"}
    if suffix not in allowed_suffixes:
        _log.error(f"Unsupported export extension '{suffix}'. Expected one of {sorted(allowed_suffixes)}.")
        raise DataValidationError(
            f"Unsupported export extension '{suffix}'. Expected one of {sorted(allowed_suffixes)}."
        )

    resolved.parent.mkdir(parents=True, exist_ok=True)

    if suffix == ".csv":
        df.drop(columns=["geometry"], errors="ignore").to_csv(resolved, index=False)
    elif suffix == ".parquet":
        df.to_parquet(resolved, index=False)
    elif isinstance(df, gpd.GeoDataFrame):
        driver = "GeoJSON" if suffix == ".geojson" else "GPKG"
        df.to_file(resolved, driver=driver)
    else:
        _log.error(f"Cannot export non-spatial DataFrame to '{suffix}'.")
        raise DataValidationError(f"Format '{suffix}' requires a GeoDataFrame.")

    _log.info(f"Saved {len(df)} intermediate row(s) to {resolved}")
    return resolved


# ------ report-linked joining and error metric computation ------

def join_real_and_simulated(
    real_df: Union[gpd.GeoDataFrame, pd.DataFrame],
    sim_df: pd.DataFrame,
    report_df: pd.DataFrame,
    real_id_col: str = "identifier",
) -> pd.DataFrame:
    """
    Deterministically link DistrictGenerator outputs to real-world GIS records via the preprocessing report:
        sim_df['dg_id'] -> report_df['dg_id', 'gis_identifier'] -> real_df[real_id_col].

    Params:
        real_df: Filtered real-world GIS GeoDataFrame or DataFrame containing real_id_col
        sim_df: Simulated annual energy DataFrame containing 'dg_id'
        report_df: Preprocessing report DataFrame containing 'dg_id' and 'gis_identifier'
        real_id_col: Building identifier column in real_df (default 'identifier')
    Returns:
        Inner-joined DataFrame (without geometry column) of matched buildings
    Raises:
        DataValidationError: If inputs are empty, missing key columns, or yield 0 matched buildings
    """
    # Check input params
    if real_df is None or not isinstance(real_df, pd.DataFrame) or len(real_df) == 0:
        _log.error("Cannot join: real_df must be a non-empty DataFrame.")
        raise DataValidationError("real_df must be a non-empty DataFrame.")

    if sim_df is None or not isinstance(sim_df, pd.DataFrame) or len(sim_df) == 0:
        _log.error("Cannot join: sim_df must be a non-empty DataFrame.")
        raise DataValidationError("sim_df must be a non-empty DataFrame.")

    if report_df is None or not isinstance(report_df, pd.DataFrame) or len(report_df) == 0:
        _log.error("Cannot join: report_df must be a non-empty DataFrame.")
        raise DataValidationError("report_df must be a non-empty DataFrame.")

    if real_id_col not in real_df.columns:
        raise DataValidationError(f"real_df is missing required join column '{real_id_col}'.")
    if "dg_id" not in sim_df.columns:
        raise DataValidationError("sim_df is missing required join column 'dg_id'.")
    if not {"dg_id", "gis_identifier"}.issubset(report_df.columns):
        raise DataValidationError("report_df must contain 'dg_id' and 'gis_identifier'.")

    # 1. Link simulation dg_id to gis_identifier via preprocessing report
    report_cols = ["dg_id", "gis_identifier"]
    if "building" in report_df.columns:
        report_cols.append("building")

    sim_linked = sim_df.merge(
        report_df[report_cols].rename(columns={"building": "report_building"}),
        on="dg_id",
        how="inner",
    )
    if len(sim_linked) == 0:
        _log.error("Zero simulated buildings matched dg_id entries in preprocessing report.")
        raise DataValidationError("No dg_id matches found between sim_df and report_df.")

    # Log non-critical warning if simulated CSV label archetype disagrees with report archetype
    if {"sim_building", "report_building"}.issubset(sim_linked.columns):
        mismatched = sim_linked[
            sim_linked["sim_building"].astype(str).str.upper()
            != sim_linked["report_building"].astype(str).str.upper()
        ]
        if len(mismatched) > 0:
            _log.warning(
                f"{len(mismatched)} building(s) have a mismatch between CSV label archetype and report archetype."
            )

    # 2. Link gis_identifier to real-world GIS records
    real_flat = real_df.drop(columns=["geometry"], errors="ignore").copy()
    real_flat[real_id_col] = real_flat[real_id_col].astype(str).str.strip()
    sim_linked["gis_identifier"] = sim_linked["gis_identifier"].astype(str).str.strip()

    merged = real_flat.merge(
        sim_linked,
        left_on=real_id_col,
        right_on="gis_identifier",
        how="inner",
    )
    if len(merged) == 0:
        _log.error("Zero buildings matched between report 'gis_identifier' and real GIS 'identifier'.")
        raise DataValidationError(
            "No matching buildings found between preprocessing report and filtered GIS dataset."
        )

    _log.info(f"Matched {len(merged)} building(s) between real GIS data and simulation outputs.")
    return merged.reset_index(drop=True)


def compute_comparison_metrics(
    merged_df: pd.DataFrame,
    real_col: str = "real_elec_kwh",
    sim_col: str = "elec_kwh",
) -> Tuple[pd.DataFrame, EvaluationSummaryContract]:
    """
    Compute per-building and district-level comparison errors and return a validated EvaluationSummaryContract.

    Params:
        merged_df: Matched DataFrame containing real_col and sim_col
        real_col: Column name for real-world annual electricity in kWh (default 'real_elec_kwh')
        sim_col: Column name for simulated annual electricity in kWh (default 'elec_kwh')
    Returns:
        Tuple of (enriched_comparison_df, EvaluationSummaryContract)
    Raises:
        DataValidationError: If merged_df is invalid, lacks columns, or has non-positive real values
    """
    # Check input params
    if merged_df is None or not isinstance(merged_df, pd.DataFrame) or len(merged_df) == 0:
        _log.error("Cannot compute metrics: merged_df must be a non-empty DataFrame.")
        raise DataValidationError("merged_df must be a non-empty DataFrame.")

    for col in (real_col, sim_col):
        if col not in merged_df.columns:
            raise DataValidationError(f"merged_df is missing required column '{col}'.")

    df = merged_df.copy()
    real_vals = pd.to_numeric(df[real_col], errors="coerce")
    sim_vals = pd.to_numeric(df[sim_col], errors="coerce")

    if real_vals.isna().any() or not np.isfinite(real_vals).all() or (real_vals <= 0.0).any():
        raise DataValidationError(f"All values in '{real_col}' must be finite and strictly positive.")

    if sim_vals.isna().any() or not np.isfinite(sim_vals).all() or (sim_vals < 0.0).any():
        raise DataValidationError(f"All values in '{sim_col}' must be finite and non-negative.")

    df[real_col] = real_vals
    df[sim_col] = sim_vals
    df["diff_kwh"] = df[sim_col] - df[real_col]
    df["abs_err_kwh"] = df["diff_kwh"].abs()
    df["rel_err_pct"] = 100.0 * df["diff_kwh"] / df[real_col]

    total_real = float(df[real_col].sum())
    total_sim = float(df[sim_col].sum())

    summary = EvaluationSummaryContract(
        matched_buildings=int(len(df)),
        total_real_kwh=round(total_real, 2),
        total_sim_kwh=round(total_sim, 2),
        district_rel_diff_pct=round(100.0 * (total_sim - total_real) / total_real, 2),
        mae_kwh=round(float(df["abs_err_kwh"].mean()), 2),
        rmse_kwh=round(float(np.sqrt(np.mean(df["diff_kwh"] ** 2))), 2),
        mape_pct=round(float(df["rel_err_pct"].abs().mean()), 2),
        median_rel_err_pct=round(float(df["rel_err_pct"].median()), 2),
    )

    return df, summary


def evaluate_electricity_scenario(
    real_df: Union[gpd.GeoDataFrame, pd.DataFrame],
    scenario: str,
    report_path: Union[str, Path],
    demands_dir: Union[str, Path] = DEFAULT_DEMANDS_DIR,
    generation_dir: Optional[Union[str, Path]] = DEFAULT_GENERATION_DIR,
    real_id_col: str = "identifier",
    real_elec_col: str = "real_elec_kwh",
    export_dir: Optional[Union[str, Path]] = None,
) -> Tuple[pd.DataFrame, EvaluationSummaryContract]:
    """
    End-to-end orchestrator that summarizes simulated 'elec' demand, loads the preprocessing report,
    joins against filtered real GIS data, computes metrics, and optionally exports CSV/JSON results.

    Params:
        real_df: Filtered real-world GIS DataFrame containing real_id_col and real_elec_col
        scenario: DistrictGenerator scenario prefix (with or without trailing underscore)
        report_path: Path to {scenario}_preprocessing_report.csv
        demands_dir: Directory containing *_timeseries.csv demand outputs
        generation_dir: Optional directory containing decentralPV/STC generation outputs
        real_id_col: Building identifier column in real_df (default 'identifier')
        real_elec_col: Real annual electricity column in kWh (default 'real_elec_kwh')
        export_dir: Optional directory to save comparison CSV and summary JSON
    Returns:
        Tuple of (comparison_df, EvaluationSummaryContract)
    Raises:
        FileNotFoundError: If simulation CSVs or preprocessing report do not exist
        DataValidationError: If joining or metric calculation fails validation
    """
    sim_df = summarize_district_annual_energy(
        scenario=scenario,
        demands_dir=demands_dir,
        generation_dir=generation_dir,
        energy_columns=("elec", "heating", "dhw", "pv"),
    )
    if "elec_kwh" not in sim_df.columns:
        raise DataValidationError(f"Simulated outputs for '{scenario}' do not contain an 'elec' column.")

    report_df = load_preprocessing_report(report_path)
    merged_df = join_real_and_simulated(
        real_df=real_df,
        sim_df=sim_df,
        report_df=report_df,
        real_id_col=real_id_col,
    )
    comparison_df, summary = compute_comparison_metrics(
        merged_df=merged_df,
        real_col=real_elec_col,
        sim_col="elec_kwh",
    )

    if export_dir is not None:
        _export_evaluation_artifacts(
            scenario=scenario.strip().rstrip("_"),
            comparison_df=comparison_df,
            summary=summary,
            export_dir=Path(export_dir),
        )

    return comparison_df, summary


# ------------------ Helper Functions ------------------

def _export_evaluation_artifacts(
    scenario: str,
    comparison_df: pd.DataFrame,
    summary: EvaluationSummaryContract,
    export_dir: Path,
) -> Tuple[Path, Path]:
    """
    Persist comparison table CSV and EvaluationSummaryContract JSON into export_dir.

    Params:
        scenario: Clean scenario identifier string
        comparison_df: Enriched per-building comparison DataFrame
        summary: Validated EvaluationSummaryContract instance
        export_dir: Destination directory path
    Returns:
        Tuple of (comparison_csv_path, summary_json_path)
    Raises:
        None
    """
    resolved_dir = export_dir.expanduser().resolve()
    resolved_dir.mkdir(parents=True, exist_ok=True)

    csv_path = resolved_dir / f"{scenario}_elec_comparison.csv"
    json_path = resolved_dir / f"{scenario}_elec_summary.json"

    comparison_df.to_csv(csv_path, sep=";", index=False, encoding="utf-8")
    json_path.write_text(summary.model_dump_json(indent=2), encoding="utf-8")

    _log.info(f"Exported evaluation artifacts to {csv_path} and {json_path}")
    return csv_path, json_path
