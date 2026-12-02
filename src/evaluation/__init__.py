"""Benchmarking, real-vs-simulated comparison metrics, and Matplotlib visualization modules."""

from src.evaluation.comparator import (
    DEFAULT_EVALUATIONS_DIR,
    compute_comparison_metrics,
    evaluate_electricity_scenario,
    filter_by_tabula_archetype,
    filter_valid_electricity,
    join_real_and_simulated,
    load_residential_with_electricity,
    save_intermediate_data,
)
from src.evaluation.plots import (
    DEFAULT_MARKERS,
    PLOT_REGISTRY,
    figure_to_png_bytes,
    plot_balance,
    plot_district_total,
    plot_duration,
    plot_elec_comparison,
    plot_energy,
    plot_energy_and_occupancy_diagnostics,
    plot_profiles,
    save_figure,
)

__all__ = [
    "DEFAULT_EVALUATIONS_DIR",
    "DEFAULT_MARKERS",
    "PLOT_REGISTRY",
    "compute_comparison_metrics",
    "evaluate_electricity_scenario",
    "figure_to_png_bytes",
    "filter_by_tabula_archetype",
    "filter_valid_electricity",
    "join_real_and_simulated",
    "load_residential_with_electricity",
    "plot_balance",
    "plot_district_total",
    "plot_duration",
    "plot_elec_comparison",
    "plot_energy",
    "plot_energy_and_occupancy_diagnostics",
    "plot_profiles",
    "save_figure",
    "save_intermediate_data",
]
