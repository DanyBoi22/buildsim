"""
Thin CLI entry point for DistrictGenerator preprocessing and simulation.

Supports:
    1. Executing an existing DistrictGenerator scenario CSV via src.simulation.runner.
    2. Preprocessing a standardized ALKIS GIS file via src.pipelines.gis_preprocessing
       into data/interim/scenarios/ and simulating it into data/results/.

Examples:
    python scripts/run_district.py -f data/interim/scenarios/mfh_set_1_dg.csv
    python scripts/run_district.py -f data/interim/filtered_gis/filtered_mfh_elec_5.parquet
    python scripts/run_district.py -f data/interim/filtered_gis/filtered_mfh_elec_5.parquet --dry-run
    python scripts/run_district.py -f data/interim/filtered_gis/filtered_mfh_elec_5.parquet --retrofit 1 --no-pv
"""

from __future__ import annotations

import argparse
import logging
import sys
from pathlib import Path
from typing import Optional, Sequence, Set, Tuple

# Ensure project root is importable when executed directly as a script before editable install
_PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(_PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(_PROJECT_ROOT))

from src.core.constants import RETROFIT_LEVELS
from src.core.contracts import ScenarioArtifactContract
from src.pipelines.gis_preprocessing import (
    DEFAULT_SCENARIOS_DIR,
    GisPreprocessor,
    GisPreprocessorConfig,
)
from src.simulation import (
    DEFAULT_RESULTS_DIR,
    SimulationConfig,
    run_simulation,
)

# Configure module-level logger
logging.basicConfig(level=logging.INFO, format="%(levelname)s | %(name)s | %(message)s")
_log = logging.getLogger(__name__)

# Supported input extensions aligned with src.core.gis_loader.ALKISDataLoader plus direct CSV
SUPPORTED_GIS_INPUTS: Set[str] = {".parquet", ".geojson", ".json", ".gpkg", ".shp", ".gml"}
SUPPORTED_INPUTS: Set[str] = {".csv"} | SUPPORTED_GIS_INPUTS


# ------------------ Public Functions ------------------

def build_parser() -> argparse.ArgumentParser:
    """
    Construct the CLI argument parser for executing DistrictGenerator from CSV or ALKIS GIS inputs.

    Params:
        None
    Returns:
        Configured argparse.ArgumentParser instance
    Raises:
        None
    """
    parser = argparse.ArgumentParser(
        description=(
            "DistrictGenerator CLI wrapper: execute an existing scenario CSV or "
            "preprocess a standardized ALKIS GIS dataset via src.pipelines.gis_preprocessing and simulate it."
        )
    )

    # Core input and output path arguments
    parser.add_argument(
        "-f",
        "--file",
        required=True,
        help=(
            "Input file path: DistrictGenerator scenario CSV (.csv) or "
            "ALKIS GIS dataset (.parquet, .geojson, .json, .gpkg, .shp, .gml)."
        ),
    )
    parser.add_argument(
        "--env-config",
        default=None,
        help="Optional path to a DistrictGenerator .env configuration file.",
    )
    parser.add_argument(
        "--result-dir",
        default=str(DEFAULT_RESULTS_DIR),
        help=f"Root output directory for DistrictGenerator results (default: {DEFAULT_RESULTS_DIR}).",
    )
    parser.add_argument(
        "--scenario-dir",
        default=str(DEFAULT_SCENARIOS_DIR),
        help=f"Output directory for GIS-generated scenario CSVs (default: {DEFAULT_SCENARIOS_DIR}).",
    )
    parser.add_argument(
        "--output-scenario",
        default=None,
        help="Optional exact destination .csv path for GIS-generated scenario (GIS inputs only).",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Preprocess GIS input and write scenario CSV only; skip DistrictGenerator simulation.",
    )
    parser.add_argument(
        "--seed",
        type=int,
        default=None,
        help="Optional integer random seed for reproducible DistrictGenerator profiles.",
    )

    # Technology and optional GIS PV attribute arguments
    parser.add_argument(
        "--retrofit",
        type=int,
        default=0,
        choices=sorted(RETROFIT_LEVELS),
        help=f"Default TABULA retrofit level when absent in GIS data (choices: {sorted(RETROFIT_LEVELS)}).",
    )
    parser.add_argument(
        "--no-pv",
        action="store_true",
        help="Skip DistrictGenerator PV/decentral device sizing and generation export.",
    )
    parser.add_argument(
        "--pv-field",
        default="solar_pvarea_value",
        help="Optional GIS column name containing total usable PV roof area in m2.",
    )
    parser.add_argument(
        "--pv-side1-field",
        default=None,
        help="Optional GIS column name for usable PV area on roof side 1 in m2.",
    )
    parser.add_argument(
        "--pv-side2-field",
        default=None,
        help="Optional GIS column name for usable PV area on roof side 2 in m2.",
    )
    parser.add_argument(
        "--gamma-field",
        default=None,
        help="Optional GIS column name for PV roof azimuth angle in degrees [-180, 180].",
    )

    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    """
    Parse CLI arguments and run GIS preprocessing and/or DistrictGenerator simulation.

    Params:
        argv: Optional list of CLI argument strings (defaults to sys.argv[1:])
    Returns:
        Process exit code (0 on success, 2 on handled validation/runtime errors)
    Raises:
        Exception: Re-raises unexpected unhandled exceptions after logging
    """
    parser = build_parser()
    args = parser.parse_args(argv)

    try:
        return _execute_workflow(args)
    except (FileNotFoundError, ValueError, RuntimeError, ImportError, NotImplementedError) as exc:
        _log.error(f"Execution failed: {exc}")
        print(f"\nERROR: {exc}", file=sys.stderr)
        return 2
    except Exception as exc:
        _log.exception(f"Unexpected error: {type(exc).__name__}: {exc}")
        print(f"\nUNEXPECTED ERROR: {type(exc).__name__}: {exc}", file=sys.stderr)
        raise


# ------------------ Helper Functions ------------------

def _validate_input_file(file_arg: str) -> Tuple[Path, str]:
    """
    Resolve input file path and validate existence and supported extension.

    Params:
        file_arg: Raw CLI path string from --file
    Returns:
        Tuple of (resolved_input_path, lowercase_suffix)
    Raises:
        NotImplementedError: If input file has .xml suffix
        FileNotFoundError: If input file does not exist
        ValueError: If input file suffix is not in SUPPORTED_INPUTS
    """
    if file_arg is None or not isinstance(file_arg, str) or len(file_arg.strip()) == 0:
        raise ValueError("Input file path must be a non-empty string.")

    input_path = Path(file_arg).expanduser().resolve()
    suffix = input_path.suffix.lower()

    if suffix == ".xml":
        raise NotImplementedError(f"XML input files are not supported: {input_path}")

    if not input_path.is_file():
        raise FileNotFoundError(f"Input file not found: {input_path}")

    if suffix not in SUPPORTED_INPUTS:
        allowed = ", ".join(sorted(SUPPORTED_INPUTS))
        raise ValueError(f"Unsupported file format {suffix!r}. Allowed: {allowed}.")

    return input_path, suffix


def _run_gis_preprocessing(input_path: Path, args: argparse.Namespace) -> ScenarioArtifactContract:
    """
    Configure GisPreprocessor from CLI arguments and generate a ScenarioArtifactContract.

    Params:
        input_path: Resolved GIS input file path
        args: Parsed argparse.Namespace
    Returns:
        Validated ScenarioArtifactContract linking scenario CSV and preprocessing report CSV
    Raises:
        ValueError: If configuration or building validation fails
        NotImplementedError: If an unsupported format or option is requested
    """
    output_target: Path = (
        Path(args.output_scenario).expanduser().resolve()
        if args.output_scenario is not None
        else Path(args.scenario_dir).expanduser().resolve() / f"{input_path.stem}_dg.csv"
    )

    preprocess_config = GisPreprocessorConfig(
        pv_field=args.pv_field,
        pv_side1_field=args.pv_side1_field,
        pv_side2_field=args.pv_side2_field,
        gamma_field=args.gamma_field,
        retrofit=args.retrofit,
    )
    preprocessor = GisPreprocessor(config=preprocess_config)
    return preprocessor.create_scenario(
        input_path=input_path,
        output_scenario=output_target,
        source_origin="gis_preprocessing",
    )


def _execute_workflow(args: argparse.Namespace) -> int:
    """
    Orchestrate either direct CSV simulation or GIS preprocessing followed by simulation.

    Params:
        args: Parsed argparse.Namespace
    Returns:
        Process exit code (0 on success)
    Raises:
        ValueError: If incompatible CLI options are supplied
        FileNotFoundError: If input or .env configuration file does not exist
        NotImplementedError: If .xml input is provided
    """
    input_path, suffix = _validate_input_file(args.file)

    # Option 1: Execute an existing DistrictGenerator scenario CSV directly
    if suffix == ".csv":
        if args.output_scenario is not None:
            raise ValueError("--output-scenario is only valid for GIS inputs, not .csv files.")
        if args.dry_run:
            _log.info("Dry-run specified for existing scenario CSV; skipping simulation.")
            return 0

        sim_config = SimulationConfig(
            scenario_path=input_path,
            env_path=args.env_config,
            result_dir=Path(args.result_dir),
            generate_pv=not args.no_pv,
            seed=args.seed,
        )
        run_simulation(sim_config)
        return 0

    # Option 2: Preprocess standardized ALKIS GIS file into ScenarioArtifactContract, then simulate
    artifact = _run_gis_preprocessing(input_path, args)
    _log.info(
        f"GIS preprocessing complete | scenario={artifact.scenario_name} | "
        f"buildings={artifact.building_count} | csv={artifact.scenario_csv_path}"
    )

    if args.dry_run:
        _log.info("Dry-run active: DistrictGenerator simulation skipped.")
        return 0

    sim_config = SimulationConfig.from_artifact(
        artifact=artifact,
        env_path=args.env_config,
        result_dir=Path(args.result_dir),
        generate_pv=not args.no_pv,
        seed=args.seed,
    )
    run_simulation(sim_config)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
