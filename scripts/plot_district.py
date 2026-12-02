"""
Thin CLI entry point for plotting DistrictGenerator demand and generation outputs.

Delegates all timeseries loading to src.simulation.postprocessor and all figure
rendering to src.evaluation.plots.

Examples:
    python scripts/plot_district.py --scenario mfh_set_1_dg --plot energy --freq ME
    python scripts/plot_district.py --scenario mfh_set_1_dg --plot balance --cols elec,pv --freq ME
    python scripts/plot_district.py --scenario mfh_set_1_dg --plot profiles --start 2015-01-15 --end 2015-01-15 --save data/results/evaluations/day.png
"""

from __future__ import annotations

import argparse
import logging
import sys
from pathlib import Path
from typing import List, Optional, Sequence

import matplotlib.pyplot as plt

# Ensure project root is importable when executed directly as a script before editable install
_PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(_PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(_PROJECT_ROOT))

from src.evaluation.plots import (
    PLOT_REGISTRY,
    plot_balance,
    plot_district_total,
    plot_duration,
    plot_energy,
    plot_profiles,
    save_figure,
)
from src.simulation.postprocessor import (
    DEFAULT_DEMANDS_DIR,
    DEFAULT_GENERATION_DIR,
    load_district_timeseries,
)

# Configure module-level logger
logging.basicConfig(level=logging.INFO, format="%(levelname)s | %(name)s | %(message)s")
_log = logging.getLogger(__name__)


# ------------------ Public Functions ------------------

def build_parser() -> argparse.ArgumentParser:
    """
    Construct the CLI argument parser for DistrictGenerator timeseries plotting.

    Params:
        None
    Returns:
        Configured argparse.ArgumentParser instance
    Raises:
        None
    """
    parser = argparse.ArgumentParser(
        description="Plot DistrictGenerator demand and generation timeseries via src.evaluation.plots."
    )
    parser.add_argument(
        "--scenario",
        required=True,
        help="Scenario prefix matching {scenario}_{dg_id}_{building}_timeseries.csv.",
    )
    parser.add_argument(
        "--dir",
        dest="demands_dir",
        default=str(DEFAULT_DEMANDS_DIR),
        help=f"Directory containing *_timeseries.csv demand outputs (default: {DEFAULT_DEMANDS_DIR}).",
    )
    parser.add_argument(
        "--gendir",
        dest="generation_dir",
        default=str(DEFAULT_GENERATION_DIR),
        help=f"Directory containing decentralPV/STC outputs (default: {DEFAULT_GENERATION_DIR}).",
    )
    parser.add_argument(
        "--plot",
        default="profiles",
        choices=sorted(PLOT_REGISTRY.keys()),
        help="Plot view to render (default: profiles).",
    )
    parser.add_argument(
        "--cols",
        default="heating,elec,dhw",
        help="Comma-separated column names to plot (default: heating,elec,dhw).",
    )
    parser.add_argument(
        "--freq",
        default="ME",
        help="Pandas resampling offset for energy/district/balance views (e.g., h, D, W, ME).",
    )
    parser.add_argument(
        "--start",
        default=None,
        help="Optional start date string for time-window slicing (e.g., 2015-01-01).",
    )
    parser.add_argument(
        "--end",
        default=None,
        help="Optional end date string for time-window slicing (e.g., 2015-01-31).",
    )
    parser.add_argument(
        "--save",
        default=None,
        help="Optional output image path (.png/.svg/.pdf); opens interactive window if omitted.",
    )
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    """
    Load DistrictGenerator profiles, render the selected plot view, and display or save the figure.

    Params:
        argv: Optional list of CLI argument strings (defaults to sys.argv[1:])
    Returns:
        Process exit code (0 on success, 2 on handled validation/file errors)
    Raises:
        Exception: Re-raises unexpected unhandled exceptions after logging
    """
    parser = build_parser()
    args = parser.parse_args(argv)

    try:
        cols = _parse_columns(args.cols)
        district = load_district_timeseries(
            scenario=args.scenario,
            demands_dir=Path(args.demands_dir),
            generation_dir=Path(args.generation_dir),
        )

        print(f"Loaded {len(district)} building(s); available columns:")
        for label, df in district.items():
            print(f"  {label}: {list(df.columns)}")

        fig = _render_selected_plot(args=args, district=district, cols=cols)

        if args.save is not None:
            saved_path = save_figure(fig, Path(args.save), dpi=150, close_fig=True)
            print(f"Saved plot to {saved_path}")
        else:
            plt.show()
        return 0
    except (FileNotFoundError, ValueError, RuntimeError) as exc:
        _log.error(f"Plot command failed: {exc}")
        print(f"\nERROR: {exc}", file=sys.stderr)
        return 2
    except Exception as exc:
        _log.exception(f"Unexpected error: {type(exc).__name__}: {exc}")
        print(f"\nUNEXPECTED ERROR: {type(exc).__name__}: {exc}", file=sys.stderr)
        raise


# ------------------ Helper Functions ------------------

def _parse_columns(raw_cols: str) -> List[str]:
    """
    Split and validate a comma-separated list of column names.

    Params:
        raw_cols: Comma-separated column string from --cols
    Returns:
        Non-empty list of stripped column name strings
    Raises:
        ValueError: If no non-empty column names are provided
    """
    cols = [c.strip() for c in str(raw_cols).split(",") if len(c.strip()) > 0]
    if len(cols) == 0:
        raise ValueError("--cols must contain at least one non-empty column name.")
    return cols


def _render_selected_plot(
    args: argparse.Namespace,
    district: dict,
    cols: List[str],
) -> plt.Figure:
    """
    Dispatch CLI arguments to the matching function in src.evaluation.plots.

    Params:
        args: Parsed argparse.Namespace
        district: Mapping of building labels to timeseries DataFrames
        cols: Validated list of column names
    Returns:
        Rendered Matplotlib Figure instance
    Raises:
        ValueError: If args.plot is not a registered view name
    """
    plot_name = args.plot
    if plot_name == "profiles":
        return plot_profiles(district=district, cols=cols, start=args.start, end=args.end)
    if plot_name == "energy":
        return plot_energy(district=district, cols=cols, freq=args.freq, start=args.start, end=args.end)
    if plot_name == "duration":
        return plot_duration(district=district, cols=cols)
    if plot_name == "district":
        return plot_district_total(
            district=district,
            col=cols[0],
            freq=args.freq,
            start=args.start,
            end=args.end,
        )
    if plot_name == "balance":
        return plot_balance(district=district, cols=cols, freq=args.freq, start=args.start, end=args.end)

    raise ValueError(f"Unsupported plot view: {plot_name!r}")


if __name__ == "__main__":
    raise SystemExit(main())
