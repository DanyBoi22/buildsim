"""
Isolated DistrictGenerator execution runner.

Wraps the untouched upstream DistrictGenerator Datahandler class, validates
inputs via Pydantic, routes outputs to data/results/ (demands/ and generation/),
and returns a validated SimulationRunContract paired with structured per-building
summary metrics.
"""

from __future__ import annotations

import logging
import math
import random
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple, Union

import numpy as np
import pandas as pd
from pydantic import BaseModel, ConfigDict, Field, model_validator

from src.core.contracts import ScenarioArtifactContract, SimulationRunContract
from src.core.gis_loader import DataValidationError

# Configure module-level logger
_log = logging.getLogger(__name__)

# Default output root and physical unit conversion constants
DEFAULT_RESULTS_DIR: Path = Path("data") / "results"
SECONDS_PER_HOUR: float = 3600.0
WATTS_PER_KW: float = 1000.0


class SimulationConfig(BaseModel):
    """Pydantic configuration for executing a DistrictGenerator simulation run."""

    model_config = ConfigDict(extra="forbid", validate_assignment=True)

    scenario_path: Path = Field(
        ...,
        description="Path to the DistrictGenerator scenario CSV file",
    )  # Input scenario CSV path
    env_path: Optional[str] = Field(
        default=None,
        description="Optional path to a DistrictGenerator .env configuration file",
    )  # Optional DG .env file path
    result_dir: Path = Field(
        default=DEFAULT_RESULTS_DIR,
        description="Root output directory for DistrictGenerator results (writes demands/ and generation/)",
    )  # Root simulation output directory
    calc_user_profiles: bool = Field(
        default=True,
        description="Whether to calculate stochastic occupant and appliance demand profiles",
    )  # Demand calculation flag
    save_user_profiles: bool = Field(
        default=True,
        description="Whether to persist timeseries demand profiles to disk",
    )  # Demand persistence flag
    generate_pv: bool = Field(
        default=True,
        description="Whether to run decentral device sizing and save PV/STC generation profiles",
    )  # PV/STC generation flag
    seed: Optional[int] = Field(
        default=None,
        description="Optional integer random seed for reproducible demand generation",
    )  # Optional RNG seed

    @model_validator(mode="after")
    def _validate_paths(self) -> "SimulationConfig":
        """
        Validate scenario path suffix, optional env_path string, and seed value.

        Params:
            None
        Returns:
            Validated SimulationConfig instance
        Raises:
            ValueError: If scenario_path is not a .csv path or env_path is an empty string
        """
        if self.scenario_path.suffix.lower() != ".csv":
            _log.error(f"Invalid scenario_path suffix: {self.scenario_path.suffix!r}. Expected '.csv'.")
            raise ValueError(
                f"SimulationConfig requires a .csv scenario_path, got {self.scenario_path.suffix!r}."
            )

        if self.env_path is not None and len(self.env_path.strip()) == 0:
            _log.error("Invalid env_path: empty string provided.")
            raise ValueError("env_path must be a non-empty string or None.")

        return self

    # ------------------ Public Functions ------------------

    @classmethod
    def from_artifact(
        cls,
        artifact: ScenarioArtifactContract,
        env_path: Optional[str] = None,
        result_dir: Path = DEFAULT_RESULTS_DIR,
        calc_user_profiles: bool = True,
        save_user_profiles: bool = True,
        generate_pv: bool = True,
        seed: Optional[int] = None,
    ) -> "SimulationConfig":
        """
        Construct a SimulationConfig directly from an upstream ScenarioArtifactContract.

        Params:
            artifact: Validated ScenarioArtifactContract emitted by any input pipeline
            env_path: Optional path to a DistrictGenerator .env configuration file
            result_dir: Root directory for simulation outputs (default data/results/)
            calc_user_profiles: Whether to calculate user demand profiles
            save_user_profiles: Whether to save timeseries CSVs to disk
            generate_pv: Whether to size decentral PV/STC devices and save generation profiles
            seed: Optional integer random seed
        Returns:
            Validated SimulationConfig instance
        Raises:
            DataValidationError: If artifact is not a ScenarioArtifactContract instance
        """
        if not isinstance(artifact, ScenarioArtifactContract):
            _log.error(f"Expected ScenarioArtifactContract, got {type(artifact)}.")
            raise DataValidationError("artifact must be a ScenarioArtifactContract instance.")

        return cls(
            scenario_path=artifact.scenario_csv_path,
            env_path=env_path,
            result_dir=result_dir,
            calc_user_profiles=calc_user_profiles,
            save_user_profiles=save_user_profiles,
            generate_pv=generate_pv,
            seed=seed,
        )


class BuildingSimulationSummary(BaseModel):
    """Structured per-building summary extracted from a completed DistrictGenerator Datahandler."""

    model_config = ConfigDict(extra="forbid")

    dg_id: int = Field(..., ge=0, description="0-based DistrictGenerator building ID")
    building: str = Field(..., min_length=1, description="TABULA building archetype (SFH, TH, MFH, AB)")
    nb_flats: Optional[int] = Field(default=None, ge=0, description="Number of flats in building")
    nb_occ_total: Optional[int] = Field(default=None, ge=0, description="Total occupants across all flats")
    nb_occ_per_flat: Optional[List[int]] = Field(
        default=None,
        description="Occupant count per flat when exposed as a sequence by DistrictGenerator",
    )  # Raw per-flat occupant counts
    reference_area_m2: float = Field(..., gt=0.0, description="DistrictGenerator reference area [m2]")
    roof_area_m2: float = Field(..., ge=0.0, description="Envelope opaque roof area [m2]")
    groundfloor_area_m2: float = Field(..., ge=0.0, description="Envelope opaque groundfloor area [m2]")
    implied_height_m: Optional[float] = Field(
        default=None,
        description="Volume / groundfloor area [m] (None if groundfloor area <= 0)",
    )  # Implied height [m]
    area_ratio: Optional[float] = Field(
        default=None,
        description="Reference area / groundfloor area ratio (None if groundfloor area <= 0)",
    )  # Reference-to-ground area ratio
    volume_m3: float = Field(..., ge=0.0, description="Building envelope volume [m3]")
    external_walls_m2: float = Field(..., ge=0.0, description="External wall surface area [m2]")
    annual_elec_kwh: Optional[float] = Field(default=None, ge=0.0, description="Annual electricity demand [kWh]")
    annual_heat_kwh: Optional[float] = Field(default=None, ge=0.0, description="Annual heating demand [kWh]")
    annual_pv_kwh: Optional[float] = Field(default=None, ge=0.0, description="Annual PV generation [kWh]")


@dataclass(frozen=True)
class SimulationResult:
    """Container holding validated simulation contract, per-building summaries, and raw Datahandler."""

    run_contract: SimulationRunContract                     # Validated output directories & metadata
    building_summaries: Tuple[BuildingSimulationSummary, ...]  # Immutable per-building metrics
    datahandler: Any                                        # Upstream DistrictGenerator Datahandler object

    # ------------------ Public Functions ------------------

    def to_summary_dataframe(self) -> pd.DataFrame:
        """
        Convert per-building simulation summaries into a pandas DataFrame.

        Params:
            None
        Returns:
            DataFrame of per-building summary fields (empty DataFrame if no summaries exist)
        Raises:
            None
        """
        if len(self.building_summaries) == 0:
            return pd.DataFrame()
        return pd.DataFrame([item.model_dump() for item in self.building_summaries])


# ------------------ Public Functions ------------------

def run_simulation(
    config: Union[SimulationConfig, ScenarioArtifactContract],
) -> SimulationResult:
    """
    Execute the 5-stage DistrictGenerator workflow and return a structured SimulationResult.

    Params:
        config: Validated SimulationConfig or upstream ScenarioArtifactContract
    Returns:
        SimulationResult containing SimulationRunContract, BuildingSimulationSummary list, and Datahandler
    Raises:
        DataValidationError: If config is invalid or scenario_path is not a .csv file
        FileNotFoundError: If scenario_path or an explicit env_path does not exist
        ImportError: If the districtgenerator package is not installed in the active environment
    """
    # Check input params
    if isinstance(config, ScenarioArtifactContract):
        active_config = SimulationConfig.from_artifact(config)
    elif isinstance(config, SimulationConfig):
        active_config = config.model_copy(deep=True)
    else:
        _log.error(f"Invalid config passed to run_simulation: {type(config)}.")
        raise DataValidationError(
            "config must be a SimulationConfig or ScenarioArtifactContract instance."
        )

    scenario_path, result_dir, env_path = _resolve_and_validate_paths(active_config)

    if active_config.seed is not None:
        _seed_random_generators(active_config.seed)

    datahandler_cls = _import_datahandler()
    demands_dir = result_dir / "demands"
    generation_dir = result_dir / "generation"
    demands_dir.mkdir(parents=True, exist_ok=True)
    generation_dir.mkdir(parents=True, exist_ok=True)

    _log.info(f"Starting DistrictGenerator | scenario={scenario_path} | results={result_dir}")

    # Datahandler loads external scenario CSVs via scenario_file_path without modifying external/districtgenerator
    data = datahandler_cls(
        scenario_name=scenario_path.stem,
        scenario_file_path=str(scenario_path.parent),
        resultPath=str(result_dir),
        env_path=env_path,
    )

    _log.info("1/5 Generating environment...")
    data.generateEnvironment()

    _log.info("2/5 Initializing buildings...")
    data.initializeBuildings()

    _log.info("3/5 Generating building envelopes...")
    data.generateBuildings()

    _log.info("4/5 Generating demand profiles...")
    data.generateDemands(
        calcUserProfiles=active_config.calc_user_profiles,
        saveUserProfiles=active_config.save_user_profiles,
    )

    if active_config.generate_pv:
        _log.info("5/5 Sizing decentral devices and saving generation profiles...")
        data.designDecentralDevices(saveGenerationProfiles=True)
    else:
        _log.info("5/5 Skipping PV/decentral device sizing (generate_pv=False).")

    # Assemble validated run contract and per-building summaries
    run_contract = SimulationRunContract(
        scenario_name=scenario_path.stem,
        scenario_csv_path=scenario_path,
        result_dir=result_dir,
        demands_dir=demands_dir,
        generation_dir=generation_dir,
        generate_pv=active_config.generate_pv,
    )
    summaries = _extract_building_summaries(data)
    _log_building_summaries(summaries)

    return SimulationResult(
        run_contract=run_contract,
        building_summaries=tuple(summaries),
        datahandler=data,
    )


# ------------------ Helper Functions ------------------

# ------ validation and setup helpers ------

def _resolve_and_validate_paths(
    config: SimulationConfig,
) -> Tuple[Path, Path, Optional[str]]:
    """
    Resolve and verify scenario_path, result_dir, and optional env_path on disk.

    Params:
        config: Validated SimulationConfig instance
    Returns:
        Tuple of (resolved_scenario_path, resolved_result_dir, resolved_env_path_or_none)
    Raises:
        FileNotFoundError: If scenario_path or an explicit env_path does not exist
        DataValidationError: If scenario_path does not have a .csv suffix
    """
    scenario_path = Path(config.scenario_path).expanduser().resolve()
    result_dir = Path(config.result_dir).expanduser().resolve()

    if not scenario_path.is_file():
        _log.error(f"DistrictGenerator scenario CSV not found: {scenario_path}")
        raise FileNotFoundError(f"DistrictGenerator scenario CSV not found: {scenario_path}")

    if scenario_path.suffix.lower() != ".csv":
        _log.error(f"Expected .csv scenario file, got {scenario_path.suffix!r}.")
        raise DataValidationError(f"Simulation runner expects a .csv file, got {scenario_path.suffix!r}.")

    resolved_env: Optional[str] = None
    if config.env_path is not None:
        env_file = Path(config.env_path).expanduser().resolve()
        if not env_file.is_file():
            _log.error(f"DistrictGenerator .env configuration not found: {env_file}")
            raise FileNotFoundError(f"DistrictGenerator .env configuration not found: {env_file}")
        resolved_env = str(env_file)

    return scenario_path, result_dir, resolved_env


def _import_datahandler() -> Any:
    """
    Import and return the upstream DistrictGenerator Datahandler class.

    Params:
        None
    Returns:
        Datahandler class reference
    Raises:
        ImportError: If districtgenerator is not installed in the active Python environment
    """
    # Prefer current upstream package root export; fall back to legacy classes subpackage
    try:
        from districtgenerator import Datahandler
        return Datahandler
    except ImportError:
        try:
            from districtgenerator.classes.datahandler import Datahandler
            return Datahandler
        except ImportError as exc:
            _log.error("Failed to import Datahandler from districtgenerator.")
            raise ImportError(
                "DistrictGenerator could not be imported. Install external/districtgenerator in editable mode "
                "or activate the virtual environment where it is installed."
            ) from exc


def _seed_random_generators(seed: int) -> None:
    """
    Seed Python and NumPy random number generators for reproducible simulation runs.

    Params:
        seed: Integer random seed
    Returns:
        None
    Raises:
        DataValidationError: If seed is not an integer
    """
    if isinstance(seed, bool) or not isinstance(seed, int):
        _log.error(f"Invalid seed type: {type(seed)}. Expected int.")
        raise DataValidationError("seed must be an integer.")

    random.seed(seed)
    np.random.seed(seed)


# ------ summary extraction and logging helpers ------

def _profile_to_kwh(profile: Optional[Iterable[float]], hours_per_step: float) -> Optional[float]:
    """
    Convert a power timeseries in Watts [W] to total annual energy in kWh with null and finiteness checks.

    Params:
        profile: Iterable of power values in Watts [W], or None
        hours_per_step: Positive timestep duration in hours
    Returns:
        Total annual energy in kWh, or None if profile is missing, empty, or non-finite
    Raises:
        None
    """
    if profile is None or not math.isfinite(hours_per_step) or hours_per_step <= 0.0:
        return None

    try:
        arr = np.asarray(list(profile), dtype=float)
    except (TypeError, ValueError):
        return None

    if arr.size == 0 or not np.isfinite(arr).all():
        return None

    return float(arr.sum()) * hours_per_step / WATTS_PER_KW


def _parse_occupant_counts(raw_occ: Any) -> Tuple[Optional[int], Optional[List[int]]]:
    """
    Normalize DistrictGenerator user.nb_occ (list of per-flat counts or scalar int) into total and list.

    Params:
        raw_occ: Raw nb_occ attribute from b["user"]
    Returns:
        Tuple of (total_occupants_or_none, per_flat_list_or_none)
    Raises:
        None
    """
    if raw_occ is None:
        return None, None

    if isinstance(raw_occ, (list, tuple, np.ndarray)):
        try:
            per_flat = [int(v) for v in raw_occ]
            return int(sum(per_flat)), per_flat
        except (TypeError, ValueError):
            return None, None

    if isinstance(raw_occ, (int, np.integer)) and not isinstance(raw_occ, bool):
        return int(raw_occ), None

    return None, None


def _build_single_building_summary(
    building: Dict[str, Any],
    hours_per_step: float,
) -> BuildingSimulationSummary:
    """
    Extract a validated BuildingSimulationSummary from one entry of data.district.

    Params:
        building: Single building dictionary from data.district
        hours_per_step: Positive timestep duration in hours
    Returns:
        Validated BuildingSimulationSummary instance
    Raises:
        KeyError: If required keys ('buildingFeatures', 'envelope', 'user') are missing
        ValueError: If numeric envelope fields are invalid
    """
    features = building["buildingFeatures"]
    envelope = building["envelope"]
    user = building["user"]

    ground_area = float(envelope.A["opaque"]["groundfloor"])
    roof_area = float(envelope.A["opaque"]["roof"])
    walls_area = float(envelope.A["opaque"]["walls"])
    volume = float(envelope.V)
    total_area = float(features["area"])

    implied_height = round(volume / ground_area, 3) if ground_area > 0.0 else None
    area_ratio = round(total_area / ground_area, 3) if ground_area > 0.0 else None

    raw_flats = getattr(user, "nb_flats", None)
    nb_flats = int(raw_flats) if isinstance(raw_flats, (int, np.integer)) and not isinstance(raw_flats, bool) else None
    nb_occ_total, nb_occ_per_flat = _parse_occupant_counts(getattr(user, "nb_occ", None))

    annual_elec = _profile_to_kwh(getattr(user, "elec", None), hours_per_step)
    annual_heat = _profile_to_kwh(getattr(user, "heat", None), hours_per_step)
    annual_pv = _profile_to_kwh(getattr(user, "generationPV", None), hours_per_step)

    return BuildingSimulationSummary(
        dg_id=int(features["id"]),
        building=str(features["building"]).strip().upper(),
        nb_flats=nb_flats,
        nb_occ_total=nb_occ_total,
        nb_occ_per_flat=nb_occ_per_flat,
        reference_area_m2=round(total_area, 2),
        roof_area_m2=round(roof_area, 2),
        groundfloor_area_m2=round(ground_area, 2),
        implied_height_m=implied_height,
        area_ratio=area_ratio,
        volume_m3=round(volume, 2),
        external_walls_m2=round(walls_area, 2),
        annual_elec_kwh=round(annual_elec, 2) if annual_elec is not None else None,
        annual_heat_kwh=round(annual_heat, 2) if annual_heat is not None else None,
        annual_pv_kwh=round(annual_pv, 2) if annual_pv is not None else None,
    )


def _extract_building_summaries(data: Any) -> List[BuildingSimulationSummary]:
    """
    Extract BuildingSimulationSummary objects for all buildings with per-building error recovery.

    Params:
        data: Completed DistrictGenerator Datahandler object
    Returns:
        List of validated BuildingSimulationSummary models
    Raises:
        None
    """
    try:
        hours_per_step = float(data.time["timeResolution"]) / SECONDS_PER_HOUR
        district = data.district
    except (AttributeError, KeyError, TypeError, ValueError) as exc:
        _log.warning(f"Skipping building summary extraction due to unexpected Datahandler structure: {exc}")
        return []

    if not math.isfinite(hours_per_step) or hours_per_step <= 0.0:
        _log.warning(f"Skipping building summary extraction: non-positive timeResolution ({hours_per_step} h).")
        return []

    summaries: List[BuildingSimulationSummary] = []
    for idx, building in enumerate(district):
        try:
            summaries.append(_build_single_building_summary(building, hours_per_step))
        except (KeyError, TypeError, ValueError, ZeroDivisionError) as exc:
            _log.warning(f"Could not extract summary for building at index {idx}: {exc}")

    return summaries


def _log_building_summaries(summaries: List[BuildingSimulationSummary]) -> None:
    """
    Log concise per-building metrics for a completed simulation run.

    Params:
        summaries: List of BuildingSimulationSummary instances
    Returns:
        None
    Raises:
        None
    """
    if len(summaries) == 0:
        return

    for item in summaries:
        elec_str = f"{item.annual_elec_kwh:.0f} kWh" if item.annual_elec_kwh is not None else "N/A"
        pv_str = f"{item.annual_pv_kwh:.0f} kWh" if item.annual_pv_kwh is not None else "N/A"
        _log.info(
            f"Building {item.dg_id} ({item.building}) | flats={item.nb_flats} | "
            f"occ={item.nb_occ_total} | area={item.reference_area_m2:.1f} m2 | "
            f"ground={item.groundfloor_area_m2:.1f} m2 | elec={elec_str} | pv={pv_str}"
        )
