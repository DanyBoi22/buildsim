"""
Visualization library for DistrictGenerator profiles, real-vs-simulated
benchmarks, and occupancy/energy diagnostics.

All plotting functions return Matplotlib Figure instances without calling
plt.show(), enabling direct reuse across Jupyter notebooks, CLI scripts, and
FastAPI endpoints (via figure_to_png_bytes).
"""

from __future__ import annotations

import io
import logging
from pathlib import Path
from typing import Callable, Dict, Iterable, List, Optional, Sequence, Tuple, Union

import matplotlib.pyplot as plt
import numpy as np
import pandas as pd
from matplotlib.lines import Line2D

from src.core.constants import map_tabula_epoch
from src.core.gis_loader import DataValidationError
from src.simulation.postprocessor import aggregate_power_to_energy

# Configure module-level logger
_log = logging.getLogger(__name__)

# Distinct marker sequence for building-group differentiation across subplots
DEFAULT_MARKERS: Tuple[str, ...] = ("o", "s", "^", "D", "v", "P", "X")


# ------------------ Public Functions ------------------

# ------ DistrictGenerator timeseries views (migrated from plot_district.py) ------

def plot_profiles(
    district: Dict[str, pd.DataFrame],
    cols: Sequence[str],
    start: Optional[str] = None,
    end: Optional[str] = None,
) -> plt.Figure:
    """
    Plot raw power timeseries [W] over time with one subplot per building.

    Params:
        district: Mapping of building label to power DataFrame in [W] with DatetimeIndex
        cols: Sequence of column names to plot (e.g., ['heating', 'elec', 'dhw'])
        start: Optional start date string for time-window slicing
        end: Optional end date string for time-window slicing
    Returns:
        Matplotlib Figure instance
    Raises:
        DataValidationError: If district or cols are invalid or empty
    """
    _validate_district_and_cols(district, cols)

    fig, axes = plt.subplots(
        len(district),
        1,
        figsize=(12, 3 * len(district)),
        sharex=True,
        squeeze=False,
    )
    for ax, (label, df) in zip(axes[:, 0], district.items()):
        sliced = _slice_time_window(df, start, end)
        present_cols = [c for c in cols if c in sliced.columns]
        if len(present_cols) > 0:
            sliced[present_cols].plot(ax=ax, linewidth=0.8)
            ax.legend(fontsize=8)
        ax.set_ylabel("Power [W]")
        ax.set_title(label, fontsize=10, loc="left")

    axes[-1, 0].set_xlabel("")
    fig.tight_layout()
    return fig


def plot_energy(
    district: Dict[str, pd.DataFrame],
    cols: Sequence[str],
    freq: str = "ME",
    start: Optional[str] = None,
    end: Optional[str] = None,
) -> plt.Figure:
    """
    Plot aggregated stacked period energy [kWh] bars with one subplot per building.

    Params:
        district: Mapping of building label to power DataFrame in [W]
        cols: Sequence of demand columns to stack (avoid mixing PV generation here; use plot_balance)
        freq: Pandas resampling frequency string (e.g., 'D', 'W', 'ME')
        start: Optional start date string
        end: Optional end date string
    Returns:
        Matplotlib Figure instance
    Raises:
        DataValidationError: If district, cols, or freq are invalid
    """
    _validate_district_and_cols(district, cols)

    fig, axes = plt.subplots(
        len(district),
        1,
        figsize=(12, 3 * len(district)),
        sharex=True,
        squeeze=False,
    )
    for ax, (label, df) in zip(axes[:, 0], district.items()):
        sliced = _slice_time_window(df, start, end)
        present_cols = [c for c in cols if c in sliced.columns]
        if len(present_cols) > 0:
            energy_df = aggregate_power_to_energy(sliced, freq=freq, columns=present_cols)
            energy_df.index = _format_period_labels(energy_df.index, freq)
            energy_df.plot(kind="bar", stacked=True, ax=ax, width=0.8)
            ax.legend(fontsize=8)
        ax.set_ylabel("Energy [kWh]")
        ax.set_title(label, fontsize=10, loc="left")
        ax.tick_params(axis="x", rotation=45)

    fig.tight_layout()
    return fig


def plot_duration(
    district: Dict[str, pd.DataFrame],
    cols: Sequence[str],
) -> plt.Figure:
    """
    Plot annual load duration curves (sorted power [W] over timesteps) for all buildings.

    Params:
        district: Mapping of building label to power DataFrame in [W]
        cols: Sequence of column names to include in the duration curves
    Returns:
        Matplotlib Figure instance
    Raises:
        DataValidationError: If district or cols are invalid or empty
    """
    _validate_district_and_cols(district, cols)

    fig, ax = plt.subplots(figsize=(10, 5))
    plotted = 0
    for label, df in district.items():
        for col in cols:
            if col in df.columns:
                sorted_series = df[col].sort_values(ascending=False).reset_index(drop=True)
                ax.plot(sorted_series.to_numpy(), label=f"{label} · {col}", linewidth=1.0)
                plotted += 1

    if plotted == 0:
        plt.close(fig)
        raise DataValidationError(f"None of the requested columns {list(cols)} exist in district profiles.")

    ax.set_xlabel("Sorted Timesteps of Year")
    ax.set_ylabel("Power [W]")
    ax.set_title("Load Duration Curve")
    ax.legend(fontsize=8)
    fig.tight_layout()
    return fig


def plot_district_total(
    district: Dict[str, pd.DataFrame],
    col: str,
    freq: str = "ME",
    start: Optional[str] = None,
    end: Optional[str] = None,
) -> plt.Figure:
    """
    Plot side-by-side period energy bars [kWh] comparing a single column across all buildings.

    Params:
        district: Mapping of building label to power DataFrame in [W]
        col: Single demand or generation column name to compare across buildings
        freq: Pandas resampling frequency string (e.g., 'D', 'W', 'ME')
        start: Optional start date string
        end: Optional end date string
    Returns:
        Matplotlib Figure instance
    Raises:
        DataValidationError: If district or col are invalid, or col is absent from all buildings
    """
    _validate_district_and_cols(district, [col])

    series_map: Dict[str, pd.Series] = {}
    for label, df in district.items():
        if col in df.columns:
            sliced = _slice_time_window(df, start, end)
            series_map[label] = aggregate_power_to_energy(sliced, freq=freq, columns=[col])[col]

    if len(series_map) == 0:
        raise DataValidationError(f"Column '{col}' was not found in any building DataFrame.")

    frame = pd.DataFrame(series_map)
    frame.index = _format_period_labels(frame.index, freq)

    fig, ax = plt.subplots(figsize=(12, 5))
    frame.plot(kind="bar", ax=ax, width=0.8)
    ax.set_ylabel(f"{col} [kWh]")
    ax.set_title(f"District Comparison: {col} ({freq})")
    ax.tick_params(axis="x", rotation=45)
    ax.legend(fontsize=8)
    fig.tight_layout()
    return fig


def plot_balance(
    district: Dict[str, pd.DataFrame],
    cols: Sequence[str],
    freq: str = "ME",
    start: Optional[str] = None,
    end: Optional[str] = None,
) -> plt.Figure:
    """
    Plot positive stacked demand bars [kWh] against negative PV generation bars per building.

    Params:
        district: Mapping of building label to power DataFrame in [W]
        cols: Sequence of columns (demand columns stacked positive; 'pv' drawn negative if present)
        freq: Pandas resampling frequency string (e.g., 'D', 'W', 'ME')
        start: Optional start date string
        end: Optional end date string
    Returns:
        Matplotlib Figure instance
    Raises:
        DataValidationError: If district or cols are invalid
    """
    _validate_district_and_cols(district, cols)

    fig, axes = plt.subplots(
        len(district),
        1,
        figsize=(12, 3 * len(district)),
        sharex=True,
        squeeze=False,
    )
    for ax, (label, df) in zip(axes[:, 0], district.items()):
        sliced = _slice_time_window(df, start, end)
        energy_df = aggregate_power_to_energy(sliced, freq=freq)
        x = np.arange(len(energy_df))
        bottom = np.zeros(len(energy_df), dtype=float)

        demand_cols = [c for c in cols if c in energy_df.columns and c != "pv"]
        for col in demand_cols:
            vals = energy_df[col].to_numpy(dtype=float)
            ax.bar(x, vals, width=0.8, bottom=bottom, label=col)
            bottom = bottom + vals

        if "pv" in energy_df.columns:
            ax.bar(x, -energy_df["pv"].to_numpy(dtype=float), width=0.8, color="tab:orange", label="pv")

        ax.axhline(0.0, color="black", linewidth=0.8)
        ax.set_xticks(x)
        ax.set_xticklabels(_format_period_labels(energy_df.index, freq), rotation=45)
        ax.set_ylabel("Energy [kWh]")
        ax.set_title(label, fontsize=10, loc="left")
        ax.legend(fontsize=8)

    fig.tight_layout()
    return fig


# Registry mapping short CLI/API plot names to plotting functions
PLOT_REGISTRY: Dict[str, Callable[..., plt.Figure]] = {
    "profiles": plot_profiles,
    "energy": plot_energy,
    "duration": plot_duration,
    "district": plot_district_total,
    "balance": plot_balance,
}


# ------ real-vs-simulated benchmarking and occupancy diagnostic plots ------

def plot_elec_comparison(
    comparison_df: pd.DataFrame,
    title_prefix: str = "MFH",
    real_col: str = "real_elec_kwh",
    sim_col: str = "elec_kwh",
) -> plt.Figure:
    """
    Plot a two-panel figure comparing real vs. simulated annual electricity (scatter + relative error histogram).

    Params:
        comparison_df: Enriched DataFrame returned by comparator.compute_comparison_metrics()
        title_prefix: Label prefix for plot titles (e.g., 'MFH')
        real_col: Column name for real annual electricity in kWh
        sim_col: Column name for simulated annual electricity in kWh
    Returns:
        Matplotlib Figure instance
    Raises:
        DataValidationError: If comparison_df is empty or missing required columns
    """
    # Check input params
    required = {real_col, sim_col, "rel_err_pct"}
    if (
        comparison_df is None
        or not isinstance(comparison_df, pd.DataFrame)
        or len(comparison_df) == 0
        or not required.issubset(comparison_df.columns)
    ):
        _log.error("Cannot plot comparison: comparison_df is empty or missing required columns.")
        raise DataValidationError(f"comparison_df must be non-empty and contain {sorted(required)}.")

    fig, axes = plt.subplots(1, 2, figsize=(12, 5))

    # 1. Real vs. Simulated scatter plot with 1:1 reference line
    ax_scatter = axes[0]
    ax_scatter.scatter(comparison_df[real_col], comparison_df[sim_col], alpha=0.75)
    max_val = max(float(comparison_df[real_col].max()), float(comparison_df[sim_col].max())) * 1.05
    ax_scatter.plot(
        [0.0, max_val],
        [0.0, max_val],
        linestyle="--",
        color="black",
        linewidth=1.0,
        label="1:1 Reference",
    )
    ax_scatter.set_xlabel("Real Annual Electricity [kWh]")
    ax_scatter.set_ylabel("Simulated Annual Electricity (elec) [kWh]")
    ax_scatter.set_title(f"{title_prefix}: Real vs. Simulated (n={len(comparison_df)})")
    ax_scatter.legend()

    # 2. Relative error histogram
    ax_hist = axes[1]
    n_bins = min(20, max(5, len(comparison_df) // 2))
    ax_hist.hist(comparison_df["rel_err_pct"], bins=n_bins, edgecolor="black")
    ax_hist.axvline(0.0, linestyle="--", color="black", linewidth=1.0)
    ax_hist.set_xlabel("Relative Error: (Sim - Real) / Real [%]")
    ax_hist.set_ylabel("Building Count")
    ax_hist.set_title("Relative Error Distribution")

    fig.tight_layout()
    return fig


def plot_energy_and_occupancy_diagnostics(
    annual_df: pd.DataFrame,
    report_df: Optional[pd.DataFrame] = None,
    summary_df: Optional[pd.DataFrame] = None,
) -> plt.Figure:
    """
    Plot annual electricity vs. heating by TABULA group (archetype, Baualtersklasse, footprint area),
    and optionally plot electricity (blue) and heating (orange) dependencies on flats and occupants.

    Params:
        annual_df: DataFrame from summarize_district_annual_energy() with dg_id, elec_kwh, heating_kwh
        report_df: Optional preprocessing report DataFrame supplying building, tabula_epoch, year, real_ground_area_m2
        summary_df: Optional DataFrame from SimulationResult.to_summary_dataframe() with dg_id, nb_flats, nb_occ_total
    Returns:
        Matplotlib Figure instance (1 panel if summary_df is None, 2x2 diagnostic grid if summary_df is supplied)
    Raises:
        DataValidationError: If annual_df is empty or missing required columns ('dg_id', 'elec_kwh', 'heating_kwh')
    """
    # Check input params
    required_annual = {"dg_id", "elec_kwh", "heating_kwh"}
    if (
        annual_df is None
        or not isinstance(annual_df, pd.DataFrame)
        or len(annual_df) == 0
        or not required_annual.issubset(annual_df.columns)
    ):
        _log.error("Invalid annual_df passed to plot_energy_and_occupancy_diagnostics.")
        raise DataValidationError(f"annual_df must be non-empty and contain {sorted(required_annual)}.")

    frame = _assemble_diagnostic_frame(annual_df, report_df=report_df, summary_df=summary_df)
    groups = sorted(frame["group_label"].unique())
    marker_map = {g: DEFAULT_MARKERS[idx % len(DEFAULT_MARKERS)] for idx, g in enumerate(groups)}

    has_occupancy = {"nb_flats", "nb_occ_total", "occ_per_flat"}.issubset(frame.columns) and (
        frame["nb_flats"].notna().any() and frame["nb_occ_total"].notna().any()
    )

    if not has_occupancy:
        fig, ax = plt.subplots(figsize=(8, 5))
        _draw_elec_vs_heat_panel(ax, frame, groups, marker_map)
        fig.tight_layout()
        return fig

    fig, axes = plt.subplots(2, 2, figsize=(13, 9))
    _draw_elec_vs_heat_panel(axes[0, 0], frame, groups, marker_map)

    legend_handles = [
        Line2D([0], [0], color="tab:blue", marker="o", linestyle="None", label="Electricity [kWh]"),
        Line2D([0], [0], color="tab:orange", marker="o", linestyle="None", label="Heating [kWh]"),
    ] + [
        Line2D([0], [0], color="gray", marker=marker_map[g], linestyle="None", label=g)
        for g in groups
    ]

    dep_specs = (
        (axes[0, 1], "nb_flats", "Number of Flats"),
        (axes[1, 0], "nb_occ_total", "Total Occupants"),
        (axes[1, 1], "occ_per_flat", "Occupants per Flat"),
    )
    for ax, x_col, x_label in dep_specs:
        for group in groups:
            sub = frame[frame["group_label"] == group]
            marker = marker_map[group]
            ax.scatter(sub[x_col], sub["elec_kwh"], color="tab:blue", marker=marker, alpha=0.8)
            ax.scatter(sub[x_col], sub["heating_kwh"], color="tab:orange", marker=marker, alpha=0.8)
        ax.set_xlabel(x_label)
        ax.set_ylabel("Annual Energy [kWh]")
        ax.set_title(f"Annual Energy vs. {x_label}")
        ax.legend(handles=legend_handles, fontsize=8)

    fig.tight_layout()
    return fig


# ------ figure export helpers for FastAPI and CLI ------

def figure_to_png_bytes(
    fig: plt.Figure,
    dpi: int = 150,
    close_fig: bool = True,
) -> bytes:
    """
    Serialize a Matplotlib Figure into PNG bytes for HTTP streaming (FastAPI) or binary storage.

    Params:
        fig: Matplotlib Figure instance
        dpi: Output resolution in dots per inch (must be > 0)
        close_fig: Whether to close the Figure after rendering to free memory
    Returns:
        Raw PNG image bytes
    Raises:
        DataValidationError: If fig is None or dpi is non-positive
    """
    if fig is None or not isinstance(fig, plt.Figure):
        raise DataValidationError("fig must be a Matplotlib Figure instance.")
    if isinstance(dpi, bool) or not isinstance(dpi, int) or dpi <= 0:
        raise DataValidationError("dpi must be a positive integer.")

    buffer = io.BytesIO()
    fig.savefig(buffer, format="png", dpi=dpi, bbox_inches="tight")
    if close_fig:
        plt.close(fig)
    buffer.seek(0)
    return buffer.getvalue()


def save_figure(
    fig: plt.Figure,
    output_path: Union[str, Path],
    dpi: int = 150,
    close_fig: bool = True,
) -> Path:
    """
    Save a Matplotlib Figure to disk and optionally close it to release resources.

    Params:
        fig: Matplotlib Figure instance
        output_path: Destination image path (e.g., .png, .svg, .pdf)
        dpi: Output resolution in dots per inch
        close_fig: Whether to close the Figure after saving
    Returns:
        Resolved Path of the written image file
    Raises:
        DataValidationError: If fig, output_path, or dpi are invalid
    """
    if fig is None or not isinstance(fig, plt.Figure):
        raise DataValidationError("fig must be a Matplotlib Figure instance.")
    if output_path is None or not isinstance(output_path, (str, Path)) or len(str(output_path).strip()) == 0:
        raise DataValidationError("output_path must be a non-empty string or Path.")
    if isinstance(dpi, bool) or not isinstance(dpi, int) or dpi <= 0:
        raise DataValidationError("dpi must be a positive integer.")

    resolved = Path(output_path).expanduser().resolve()
    resolved.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(resolved, dpi=dpi, bbox_inches="tight")
    if close_fig:
        plt.close(fig)

    _log.info(f"Saved plot figure to {resolved}")
    return resolved


# ------------------ Helper Functions ------------------

def _validate_district_and_cols(district: Dict[str, pd.DataFrame], cols: Sequence[str]) -> None:
    """
    Validate non-empty district dictionary and non-empty column sequence.

    Params:
        district: Mapping of building labels to DataFrames
        cols: Sequence of column name strings
    Returns:
        None
    Raises:
        DataValidationError: If district or cols are invalid or empty
    """
    if district is None or not isinstance(district, dict) or len(district) == 0:
        _log.error("Invalid district passed to plotting function: must be a non-empty dict.")
        raise DataValidationError("district must be a non-empty dictionary of DataFrames.")

    if cols is None or len(list(cols)) == 0:
        _log.error("Invalid cols passed to plotting function: must be non-empty.")
        raise DataValidationError("cols must be a non-empty sequence of column names.")


def _slice_time_window(
    df: pd.DataFrame,
    start: Optional[str],
    end: Optional[str],
) -> pd.DataFrame:
    """
    Slice a DatetimeIndex DataFrame by optional start and end timestamp strings while preserving attrs.

    Params:
        df: Power DataFrame with DatetimeIndex
        start: Optional start date/time string
        end: Optional end date/time string
    Returns:
        Sliced DataFrame copy with attrs preserved
    Raises:
        None
    """
    sliced = df.loc[start:end].copy()
    sliced.attrs = dict(df.attrs)
    return sliced


def _format_period_labels(index: pd.DatetimeIndex, freq: str) -> pd.Index:
    """
    Format DatetimeIndex period labels cleanly for monthly vs. sub-monthly bar charts.

    Params:
        index: Resampled DatetimeIndex
        freq: Pandas frequency string
    Returns:
        Formatted string Index
    Raises:
        None
    """
    fmt = "%b" if freq.upper().startswith("M") else "%d.%m"
    return index.strftime(fmt)


def _assemble_diagnostic_frame(
    annual_df: pd.DataFrame,
    report_df: Optional[pd.DataFrame],
    summary_df: Optional[pd.DataFrame],
) -> pd.DataFrame:
    """
    Merge annual energy totals with optional preprocessing report and occupancy summary fields.

    Params:
        annual_df: Annual energy summary DataFrame
        report_df: Optional preprocessing report DataFrame
        summary_df: Optional building simulation summary DataFrame
    Returns:
        Merged DataFrame with 'group_label' and optional occupancy columns
    Raises:
        None
    """
    frame = annual_df.copy()

    if report_df is not None and isinstance(report_df, pd.DataFrame) and "dg_id" in report_df.columns:
        keep_rep = [
            c
            for c in ("dg_id", "building", "tabula_epoch", "year", "real_ground_area_m2")
            if c in report_df.columns
        ]
        frame = frame.merge(report_df[keep_rep], on="dg_id", how="left")

    # Build human-readable TABULA group label (archetype | Class X (area m2))
    labels: List[str] = []
    for _, row in frame.iterrows():
        b_type = str(row.get("building") or row.get("sim_building") or "Building")
        raw_epoch = row.get("tabula_epoch")
        if raw_epoch is not None and pd.notna(raw_epoch) and len(str(raw_epoch).strip()) > 0:
            epoch_str = str(raw_epoch).strip()
        elif "year" in row.index and pd.notna(row.get("year")):
            epoch_str = map_tabula_epoch(row["year"])
        else:
            epoch_str = None

        area_val = row.get("real_ground_area_m2")
        if epoch_str is not None and area_val is not None and pd.notna(area_val):
            labels.append(f"{b_type} | Class {epoch_str} ({float(area_val):.0f} m²)")
        elif epoch_str is not None:
            labels.append(f"{b_type} | Class {epoch_str}")
        else:
            labels.append(b_type)
    frame["group_label"] = labels

    # Optionally attach occupancy metrics (nb_flats, nb_occ_total, occ_per_flat)
    if summary_df is not None and isinstance(summary_df, pd.DataFrame) and "dg_id" in summary_df.columns:
        occ_cols = [c for c in ("dg_id", "nb_flats", "nb_occ_total") if c in summary_df.columns]
        if len(occ_cols) > 1:
            frame = frame.merge(summary_df[occ_cols], on="dg_id", how="left")
            if {"nb_flats", "nb_occ_total"}.issubset(frame.columns):
                flats = pd.to_numeric(frame["nb_flats"], errors="coerce")
                occ = pd.to_numeric(frame["nb_occ_total"], errors="coerce")
                frame["occ_per_flat"] = np.where(flats > 0, occ / flats, np.nan)

    return frame


def _draw_elec_vs_heat_panel(
    ax: plt.Axes,
    frame: pd.DataFrame,
    groups: List[str],
    marker_map: Dict[str, str],
) -> None:
    """
    Draw the annual electricity vs. annual heating scatter subplot grouped by TABULA building class.

    Params:
        ax: Target Matplotlib Axes
        frame: Assembled diagnostic DataFrame
        groups: Sorted unique group labels
        marker_map: Mapping of group label to Matplotlib marker symbol
    Returns:
        None
    Raises:
        None
    """
    for group in groups:
        sub = frame[frame["group_label"] == group]
        ax.scatter(
            sub["elec_kwh"],
            sub["heating_kwh"],
            marker=marker_map[group],
            label=f"{group} (n={len(sub)})",
            alpha=0.8,
        )
    ax.set_xlabel("Annual Electricity Demand [kWh]")
    ax.set_ylabel("Annual Heating Demand [kWh]")
    ax.set_title("Annual Electricity vs. Heating")
    ax.legend(fontsize=8)
