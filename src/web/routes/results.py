"""
FastAPI routes for inspecting simulated annual energy tables, streaming
thread-safe Matplotlib PNG charts, executing real-vs-simulated electricity
benchmarks, and downloading generated workspace artifacts.
"""

from __future__ import annotations

import json
import logging
import threading
from pathlib import Path
from typing import Any, Dict, List, Optional

import pandas as pd
from fastapi import APIRouter, Query, Request
from fastapi.responses import FileResponse, Response
from pydantic import BaseModel, ConfigDict, Field

from src.core.constants import WOHNGEBAEUDE_CODES
from src.core.gis_loader import DataValidationError
from src.evaluation import (
    PLOT_REGISTRY,
    evaluate_electricity_scenario,
    figure_to_png_bytes,
    filter_by_tabula_archetype,
    filter_valid_electricity,
    load_residential_with_electricity,
    plot_balance,
    plot_district_total,
    plot_duration,
    plot_elec_comparison,
    plot_energy,
    plot_energy_and_occupancy_diagnostics,
    plot_profiles,
)
from src.simulation import (
    load_district_timeseries,
    load_preprocessing_report,
    summarize_district_annual_energy,
)
from src.web.paths import (
    discover_simulated_scenarios,
    ensure_data_directories,
    resolve_safe_data_path,
    sanitize_filename,
)

# Configure module-level logger
_log = logging.getLogger(__name__)

# Serialize all Matplotlib rendering calls so concurrent HTTP requests remain thread-safe
_PLOT_LOCK = threading.Lock()

router = APIRouter(prefix="/api/results", tags=["results"])


class ElectricityBenchmarkRequest(BaseModel):
    """Pydantic request contract for running real-vs-simulated electricity benchmarking."""

    model_config = ConfigDict(extra="forbid")

    scenario_name: str = Field(..., min_length=1, description="Simulated scenario stem")
    real_gis_path: str = Field(
        ...,
        min_length=1,
        description="Relative path to real GIS dataset containing electricity column under data/",
    )  # Real GIS dataset path
    report_path: Optional[str] = Field(
        default=None,
        description="Optional relative path to preprocessing report CSV (auto-discovered if None)",
    )  # Optional report CSV path
    elec_col: str = Field(default="elec_value", description="Real yearly electricity column name")
    elec_unit_to_kwh: float = Field(default=1.0, gt=0.0, description="Multiplier converting elec_col to kWh")
    only_high_confidence: bool = Field(default=False, description="Keep only elec_high_confidence == True")
    elec_conf_col: str = Field(default="elec_high_confidence", description="Boolean confidence column name")
    target_archetypes: Optional[List[str]] = Field(
        default_factory=lambda: ["MFH"],
        description="Optional list of TABULA archetypes to evaluate (None keeps all residential)",
    )  # Optional archetype filter


# ------------------ Route Endpoints ------------------

@router.get("/scenarios")
def list_simulated_scenarios(request: Request) -> List[Dict[str, Any]]:
    """
    List all simulated scenarios present in data/results/demands/ with companion metadata.

    Params:
        request: Active FastAPI Request
    Returns:
        List of simulated scenario metadata dictionaries
    Raises:
        None
    """
    project_root: Path = request.app.state.project_root
    dirs = ensure_data_directories(project_root)
    return discover_simulated_scenarios(dirs["demands"], dirs["scenarios"], dirs["evaluations"])


@router.get("/annual/{scenario}")
def get_annual_energy_table(request: Request, scenario: str) -> Dict[str, Any]:
    """
    Aggregate annual energy totals [kWh] and available timeseries columns for a simulated scenario.

    Params:
        request: Active FastAPI Request
        scenario: Simulated scenario name prefix
    Returns:
        Dictionary with scenario metadata, available columns, and annual energy records
    Raises:
        FileNotFoundError: If no demand CSVs exist for scenario
        DataValidationError: If scenario is empty or no valid building profiles exist
    """
    project_root: Path = request.app.state.project_root
    dirs = ensure_data_directories(project_root)

    clean_scenario = sanitize_filename(scenario.strip().rstrip("_"))
    annual_df = summarize_district_annual_energy(
        scenario=clean_scenario,
        demands_dir=dirs["demands"],
        generation_dir=dirs["generation"],
    )

    # Also report available raw columns from the first loaded building profile
    district = load_district_timeseries(
        scenario=clean_scenario,
        demands_dir=dirs["demands"],
        generation_dir=dirs["generation"],
    )
    available_cols = sorted({col for df in district.values() for col in df.columns})
    clean_rows = annual_df.astype(object).where(annual_df.notna(), None).to_dict(orient="records")

    return {
        "scenario_name": clean_scenario,
        "building_count": int(len(annual_df)),
        "available_columns": available_cols,
        "rows": clean_rows,
    }


@router.get("/plot/{scenario}")
def render_scenario_plot(
    request: Request,
    scenario: str,
    plot_type: str = Query(default="energy", description="One of profiles, energy, duration, district, balance, diagnostics"),
    cols: str = Query(default="heating,elec,dhw", description="Comma-separated column names"),
    freq: str = Query(default="ME", description="Resampling frequency: h, D, W, ME"),
    start: Optional[str] = Query(default=None, description="Optional start date string"),
    end: Optional[str] = Query(default=None, description="Optional end date string"),
) -> Response:
    """
    Render a DistrictGenerator timeseries or diagnostic Matplotlib chart and stream it as image/png.

    Params:
        request: Active FastAPI Request
        scenario: Simulated scenario stem
        plot_type: View name ('profiles', 'energy', 'duration', 'district', 'balance', or 'diagnostics')
        cols: Comma-separated timeseries column names
        freq: Pandas resampling frequency string
        start: Optional start date string
        end: Optional end date string
    Returns:
        FastAPI Response with PNG bytes (media_type='image/png')
    Raises:
        FileNotFoundError: If scenario demand CSVs do not exist
        DataValidationError: If plot_type or columns are invalid
    """
    project_root: Path = request.app.state.project_root
    dirs = ensure_data_directories(project_root)

    clean_scenario = sanitize_filename(scenario.strip().rstrip("_"))
    clean_plot = plot_type.strip().lower()
    allowed_views = set(PLOT_REGISTRY.keys()) | {"diagnostics"}
    if clean_plot not in allowed_views:
        raise DataValidationError(f"Unsupported plot_type {plot_type!r}. Allowed: {sorted(allowed_views)}.")

    parsed_cols = [c.strip() for c in cols.split(",") if len(c.strip()) > 0]
    if clean_plot != "diagnostics" and len(parsed_cols) == 0:
        raise DataValidationError("cols must contain at least one non-empty column name.")

    clean_start = start.strip() if start and len(start.strip()) > 0 else None
    clean_end = end.strip() if end and len(end.strip()) > 0 else None

    if clean_plot == "diagnostics":
        annual_df = summarize_district_annual_energy(
            scenario=clean_scenario,
            demands_dir=dirs["demands"],
            generation_dir=dirs["generation"],
            energy_columns=("elec", "heating", "dhw", "pv"),
        )
        report_df = _load_optional_report(dirs["scenarios"] / f"{clean_scenario}_preprocessing_report.csv")
        summary_df = _load_optional_sim_summary(dirs["evaluations"] / f"{clean_scenario}_sim_summary.json")

        with _PLOT_LOCK:
            fig = plot_energy_and_occupancy_diagnostics(
                annual_df=annual_df,
                report_df=report_df,
                summary_df=summary_df,
            )
            png_bytes = figure_to_png_bytes(fig, dpi=140, close_fig=True)
        return Response(content=png_bytes, media_type="image/png")

    district = load_district_timeseries(
        scenario=clean_scenario,
        demands_dir=dirs["demands"],
        generation_dir=dirs["generation"],
    )

    with _PLOT_LOCK:
        if clean_plot == "profiles":
            fig = plot_profiles(district, parsed_cols, start=clean_start, end=clean_end)
        elif clean_plot == "energy":
            fig = plot_energy(district, parsed_cols, freq=freq, start=clean_start, end=clean_end)
        elif clean_plot == "duration":
            fig = plot_duration(district, parsed_cols)
        elif clean_plot == "district":
            fig = plot_district_total(district, parsed_cols[0], freq=freq, start=clean_start, end=clean_end)
        else:
            fig = plot_balance(district, parsed_cols, freq=freq, start=clean_start, end=clean_end)

        png_bytes = figure_to_png_bytes(fig, dpi=140, close_fig=True)

    return Response(content=png_bytes, media_type="image/png")


@router.post("/evaluate")
def run_electricity_benchmark(
    request: Request,
    payload: ElectricityBenchmarkRequest,
) -> Dict[str, Any]:
    """
    Benchmark simulated annual electricity demand against real-world GIS electricity consumption.

    Params:
        request: Active FastAPI Request
        payload: Validated ElectricityBenchmarkRequest
    Returns:
        Dictionary containing EvaluationSummaryContract, preview rows, and exported artifact paths
    Raises:
        FileNotFoundError: If GIS file, preprocessing report, or simulation CSVs do not exist
        DataValidationError: If filtering, joining, or metric computation fails
    """
    project_root: Path = request.app.state.project_root
    dirs = ensure_data_directories(project_root)

    clean_scenario = sanitize_filename(payload.scenario_name.strip().rstrip("_"))
    gis_file = resolve_safe_data_path(project_root, payload.real_gis_path, must_exist=True)

    if payload.report_path is not None and len(payload.report_path.strip()) > 0:
        report_file = resolve_safe_data_path(project_root, payload.report_path, must_exist=True)
    else:
        report_file = dirs["scenarios"] / f"{clean_scenario}_preprocessing_report.csv"
        if not report_file.is_file():
            raise FileNotFoundError(
                f"Preprocessing report not found at {report_file.relative_to(project_root).as_posix()}."
            )

    # 1. Load and filter real-world GIS electricity records
    extra_cols = [payload.elec_conf_col] if payload.only_high_confidence else None
    res_gdf, _ = load_residential_with_electricity(
        source=gis_file,
        elec_col=payload.elec_col,
        extra_columns=extra_cols,
        allowed_function_codes=WOHNGEBAEUDE_CODES,
    )
    real_elec_gdf = filter_valid_electricity(
        gdf=res_gdf,
        elec_col=payload.elec_col,
        elec_unit_to_kwh=payload.elec_unit_to_kwh,
        only_high_confidence=payload.only_high_confidence,
        elec_conf_col=payload.elec_conf_col,
    )
    if payload.target_archetypes is not None and len(payload.target_archetypes) > 0:
        real_elec_gdf = filter_by_tabula_archetype(
            gdf=real_elec_gdf,
            target_archetypes=payload.target_archetypes,
        )

    # 2. Execute report-linked evaluation and persist CSV/JSON artifacts
    comparison_df, summary = evaluate_electricity_scenario(
        real_df=real_elec_gdf,
        scenario=clean_scenario,
        report_path=report_file,
        demands_dir=dirs["demands"],
        generation_dir=dirs["generation"],
        export_dir=dirs["evaluations"],
    )

    csv_rel = (dirs["evaluations"] / f"{clean_scenario}_elec_comparison.csv").relative_to(project_root).as_posix()
    json_rel = (dirs["evaluations"] / f"{clean_scenario}_elec_summary.json").relative_to(project_root).as_posix()

    display_cols = [
        c
        for c in (
            "dg_id",
            "sim_label",
            "identifier",
            "tabula_epoch",
            "baujahr",
            "grundflaeche",
            "real_elec_kwh",
            "elec_kwh",
            "diff_kwh",
            "rel_err_pct",
        )
        if c in comparison_df.columns
    ]
    preview = comparison_df[display_cols].head(50).astype(object)
    preview = preview.where(preview.notna(), None).to_dict(orient="records")

    return {
        "scenario_name": clean_scenario,
        "summary": summary.model_dump(mode="json"),
        "comparison_csv_path": csv_rel,
        "summary_json_path": json_rel,
        "plot_url": f"/api/results/plot-comparison/{clean_scenario}",
        "rows": preview,
    }


@router.get("/plot-comparison/{scenario}")
def render_comparison_plot(
    request: Request,
    scenario: str,
    title_prefix: str = Query(default="Benchmark", description="Plot title prefix"),
) -> Response:
    """
    Stream the real-vs-simulated electricity comparison chart PNG from the saved evaluation CSV.

    Params:
        request: Active FastAPI Request
        scenario: Evaluated scenario stem
        title_prefix: Label prefix for plot title
    Returns:
        FastAPI Response with PNG bytes (media_type='image/png')
    Raises:
        FileNotFoundError: If the evaluation CSV has not been generated yet
        DataValidationError: If the evaluation CSV is malformed
    """
    project_root: Path = request.app.state.project_root
    dirs = ensure_data_directories(project_root)

    clean_scenario = sanitize_filename(scenario.strip().rstrip("_"))
    csv_path = dirs["evaluations"] / f"{clean_scenario}_elec_comparison.csv"
    if not csv_path.is_file():
        raise FileNotFoundError(
            f"Evaluation CSV not found for '{clean_scenario}'. Run POST /api/results/evaluate first."
        )

    comparison_df = pd.read_csv(csv_path, sep=";")
    with _PLOT_LOCK:
        fig = plot_elec_comparison(
            comparison_df=comparison_df,
            title_prefix=title_prefix,
            real_col="real_elec_kwh",
            sim_col="elec_kwh",
        )
        png_bytes = figure_to_png_bytes(fig, dpi=140, close_fig=True)

    return Response(content=png_bytes, media_type="image/png")


@router.get("/download")
def download_workspace_artifact(
    request: Request,
    path: str = Query(..., min_length=1, description="Relative path inside data/"),
) -> FileResponse:
    """
    Download a workspace artifact residing safely inside project_root/data/.

    Params:
        request: Active FastAPI Request
        path: Relative path under data/ (e.g., 'data/interim/scenarios/mfh_dg.csv')
    Returns:
        FastAPI FileResponse streaming the requested file
    Raises:
        FileNotFoundError: If file does not exist
        DataValidationError: If path escapes project_root/data/
    """
    project_root: Path = request.app.state.project_root
    target_file = resolve_safe_data_path(project_root, path, must_exist=True)
    return FileResponse(path=str(target_file), filename=target_file.name)


# ------------------ Helper Functions ------------------

def _load_optional_report(report_path: Path) -> Optional[pd.DataFrame]:
    """
    Load preprocessing report CSV if present, logging a warning instead of failing if unreadable.

    Params:
        report_path: Candidate path to {scenario}_preprocessing_report.csv
    Returns:
        Report DataFrame or None
    Raises:
        None
    """
    if not report_path.is_file():
        return None
    try:
        return load_preprocessing_report(report_path)
    except (FileNotFoundError, DataValidationError, ValueError, OSError) as exc:
        _log.warning(f"Ignoring unreadable preprocessing report '{report_path.name}': {exc}")
        return None


def _load_optional_sim_summary(summary_path: Path) -> Optional[pd.DataFrame]:
    """
    Load cached building simulation summary JSON if present for occupancy diagnostics.

    Params:
        summary_path: Candidate path to {scenario}_sim_summary.json
    Returns:
        Summary DataFrame or None
    Raises:
        None
    """
    if not summary_path.is_file():
        return None
    try:
        raw = json.loads(summary_path.read_text(encoding="utf-8"))
        if isinstance(raw, list) and len(raw) > 0:
            return pd.DataFrame(raw)
    except (OSError, ValueError, TypeError) as exc:
        _log.warning(f"Ignoring unreadable simulation summary '{summary_path.name}': {exc}")
    return None
