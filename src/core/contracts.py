"""
Shared Pydantic data contracts and scenario schema constants connecting
the core layer, input pipelines, DistrictGenerator simulation runner,
evaluation modules, and FastAPI web controllers.
"""

import logging
from pathlib import Path
from typing import Any, Dict, List, Optional, Union

from pydantic import BaseModel, ConfigDict, Field

from src.core.constants import CRS_METRIC, CRS_WGS84, MINIMUM_GDF_COLUMNS, WOHNGEBAEUDE_CODES

# Configure module-level logger
_log = logging.getLogger(__name__)

# Standardized 18-column DistrictGenerator scenario CSV schema
SCENARIO_COLUMNS: List[str] = [
    "id",
    "building",
    "year",
    "retrofit",
    "construction_type",
    "night_setback",
    "area",
    "heater",
    "dhw_heater",
    "cooling",
    "EV",
    "f_TES",
    "f_BAT",
    "f_PV1",
    "f_PV2",
    "f_STC",
    "gamma_PV",
    "ev_charging",
]


class CoreFilterContract(BaseModel):
    """Validated filter specification shared across GIS loading and pipeline stages."""

    model_config = ConfigDict(extra="forbid", validate_assignment=True)

    target_crs: str = Field(default=CRS_METRIC, min_length=1, description="Target metric CRS")
    keep_columns: List[str] = Field(
        default_factory=lambda: sorted(MINIMUM_GDF_COLUMNS),
        description="Required GIS columns enforced for presence and completeness",
    )  # Mandatory GIS columns
    optional_columns: List[str] = Field(
        default_factory=list,
        description="Optional GIS columns preserved when present",
    )  # Optional GIS columns
    allowed_function_codes: Optional[List[int]] = Field(
        default_factory=lambda: sorted(WOHNGEBAEUDE_CODES),
        description="Allowed ALKIS gebaeudefunktion codes (None retains all)",
    )  # Allowed ALKIS function codes
    min_valid_year: int = Field(default=1500, ge=1, description="Minimum valid baujahr")
    max_valid_year: int = Field(default=2026, ge=1, description="Maximum valid baujahr")
    min_footprint_area_m2: float = Field(default=10.0, gt=0.0, description="Minimum grundflaeche in m2")
    max_footprint_area_m2: float = Field(default=50000.0, gt=0.0, description="Maximum grundflaeche in m2")
    drop_incomplete_rows: bool = Field(default=True, description="Drop rows with nulls in keep_columns")
    border_polygon: Optional[List[List[float]]] = Field(
        default=None,
        description="Optional spatial clip polygon coordinate pairs",
    )  # Optional clip polygon coordinates
    border_crs: str = Field(default=CRS_WGS84, min_length=1, description="CRS of border_polygon")


class ModuleOutputModel(BaseModel):
    """Base Pydantic contract for pluggable district statistical analyzer modules."""

    model_config = ConfigDict(extra="forbid")


class AreaDistributionStats(BaseModel):
    """Summary statistics for building footprint area (grundflaeche in m2)."""

    model_config = ConfigDict(extra="forbid")

    count: int = Field(..., ge=1)               # Sample size
    mean_m2: float = Field(..., gt=0.0)         # Arithmetic mean in m2
    std_m2: float = Field(..., ge=0.0)          # Sample standard deviation in m2
    min_m2: float = Field(..., gt=0.0)          # Minimum area in m2
    p25_m2: float = Field(..., gt=0.0)          # 25th percentile area in m2
    p50_median_m2: float = Field(..., gt=0.0)   # 50th percentile (median) area in m2
    p75_m2: float = Field(..., gt=0.0)          # 75th percentile area in m2
    max_m2: float = Field(..., gt=0.0)          # Maximum area in m2


class EpochStats(BaseModel):
    """Statistics for a single TABULA construction epoch nested within an archetype."""

    model_config = ConfigDict(extra="forbid")

    count: int = Field(..., ge=1)                                  # Building count in cell
    share_within_archetype: float = Field(..., ge=0.0, le=1.0)     # P(Epoch | Archetype)
    footprint_area_m2: AreaDistributionStats                       # Footprint area distribution in m2


class ArchetypeStats(BaseModel):
    """Statistical profile for a single TABULA building archetype."""

    model_config = ConfigDict(extra="forbid")

    count: int = Field(..., ge=1)                                  # Buildings of this archetype
    share_of_buildings: float = Field(..., ge=0.0, le=1.0)         # Marginal P(Archetype)
    alkis_function_code_shares: Dict[str, float]                   # Conditional P(Code | Archetype)
    epoch_distribution: Dict[str, float]                           # Conditional P(Epoch | Archetype)
    epochs: Dict[str, EpochStats]                                  # Nested epoch -> area stats


class ResidentialTypologyOutput(ModuleOutputModel):
    """Validated output contract for residential TABULA typology profiling."""

    total_buildings_analyzed: int = Field(..., ge=1)               # Analyzed building count
    archetype_distribution: Dict[str, float]                       # Marginal archetype shares
    archetypes: Dict[str, ArchetypeStats]                          # Per-archetype nested statistics


class DistrictProfileOutput(BaseModel):
    """Top-level district statistical profile contract shared by profiler, synthetic generator, and web API."""

    model_config = ConfigDict(extra="forbid")

    schema_version: str = Field(default="2.0.0", description="Profile contract version")
    district_name: str = Field(..., min_length=1, description="Profiled district identifier")
    target_crs: str = Field(..., min_length=1, description="Metric CRS code (e.g., EPSG:25832)")
    initial_building_count: int = Field(..., ge=1, description="Row count before filtering")
    filtered_building_count: int = Field(..., ge=1, description="Row count after filtering")
    filter_config: Dict[str, Any] = Field(default_factory=dict, description="Serialized filter settings")
    modules: Dict[str, Union[ResidentialTypologyOutput, ModuleOutputModel, Dict[str, Any]]] = Field(
        default_factory=dict,
        description="Outputs keyed by analyzer module name",
    )  # Registered module outputs

    # ------------------ Public Functions ------------------

    def to_json_file(self, output_path: Union[str, Path]) -> Path:
        """
        Serialize this DistrictProfileOutput instance to a UTF-8 JSON file.

        Params:
            output_path: Target .json file path or directory path
        Returns:
            Resolved Path of the written JSON file
        Raises:
            ValueError: If output_path is empty or invalid
        """
        if output_path is None or not isinstance(output_path, (str, Path)) or len(str(output_path).strip()) == 0:
            _log.error("Invalid output_path passed to DistrictProfileOutput.to_json_file.")
            raise ValueError("output_path must be a non-empty string or Path.")

        resolved = Path(output_path).expanduser().resolve()
        if resolved.is_dir() or resolved.suffix.lower() != ".json":
            resolved.mkdir(parents=True, exist_ok=True)
            safe_name = self.district_name.strip().lower().replace(" ", "_")
            resolved = resolved / f"{safe_name}_profile.json"
        else:
            resolved.parent.mkdir(parents=True, exist_ok=True)

        resolved.write_text(self.model_dump_json(indent=2), encoding="utf-8")
        _log.info(f"Wrote DistrictProfileOutput JSON to {resolved}")
        return resolved

    @classmethod
    def from_json_file(cls, input_path: Union[str, Path]) -> "DistrictProfileOutput":
        """
        Load and validate a DistrictProfileOutput JSON artifact from disk.

        Params:
            input_path: Path to an existing profile JSON file
        Returns:
            Validated DistrictProfileOutput instance
        Raises:
            FileNotFoundError: If input_path does not exist
            ValueError: If JSON fails schema validation
        """
        if input_path is None or not isinstance(input_path, (str, Path)) or len(str(input_path).strip()) == 0:
            _log.error("Invalid input_path passed to DistrictProfileOutput.from_json_file.")
            raise ValueError("input_path must be a non-empty string or Path.")

        path = Path(input_path).expanduser().resolve()
        if not path.exists() or not path.is_file():
            _log.error(f"Profile JSON file not found: {path}")
            raise FileNotFoundError(f"Profile JSON file not found: {path}")

        try:
            raw_text = path.read_text(encoding="utf-8")
            return cls.model_validate_json(raw_text)
        except Exception as exc:
            _log.error(f"Failed to validate DistrictProfileOutput from '{path}': {exc}")
            raise ValueError(f"Invalid profile JSON in '{path}': {exc}") from exc


class ScenarioArtifactContract(BaseModel):
    """Contract linking a DistrictGenerator scenario CSV to its preprocessing report and source metadata."""

    model_config = ConfigDict(extra="forbid", validate_assignment=True)

    scenario_name: str = Field(..., min_length=1, description="Scenario identifier matching CSV stem")
    scenario_csv_path: Path = Field(..., description="Path to semicolon-delimited scenario CSV")
    report_csv_path: Optional[Path] = Field(
        default=None,
        description="Optional path to {scenario_name}_preprocessing_report.csv mapping dg_id to identifier",
    )  # Optional dg_id -> GIS identifier mapping CSV
    source_origin: str = Field(
        default="gis_preprocessing",
        description="Pipeline origin ('gis_preprocessing', 'synthetic_gis', 'user_scenario', or 'external')",
    )  # Producing pipeline identifier
    building_count: int = Field(..., ge=1, description="Number of buildings in the scenario CSV")


class SimulationRunContract(BaseModel):
    """Contract describing a DistrictGenerator simulation execution and its output directories."""

    model_config = ConfigDict(extra="forbid", validate_assignment=True)

    scenario_name: str = Field(..., min_length=1, description="Simulated scenario stem")
    scenario_csv_path: Path = Field(..., description="Executed scenario CSV path")
    result_dir: Path = Field(default=Path("data/results"), description="Root output directory")
    demands_dir: Path = Field(
        default=Path("data/results/demands"),
        description="Directory containing *_timeseries.csv demand outputs",
    )  # Demand timeseries folder
    generation_dir: Path = Field(
        default=Path("data/results/generation"),
        description="Directory containing decentralPV/STC timeseries outputs",
    )  # Generation timeseries folder
    generate_pv: bool = Field(default=True, description="Whether PV/decentral device sizing ran")


class EvaluationSummaryContract(BaseModel):
    """Summary error metrics comparing real-world and simulated annual electricity demand [kWh]."""

    model_config = ConfigDict(extra="forbid", validate_assignment=True)

    matched_buildings: int = Field(..., ge=1, description="Count of matched buildings")
    total_real_kwh: float = Field(..., gt=0.0, description="Sum of real annual electricity [kWh]")
    total_sim_kwh: float = Field(..., ge=0.0, description="Sum of simulated annual electricity [kWh]")
    district_rel_diff_pct: float = Field(..., description="Relative district total difference [%]")
    mae_kwh: float = Field(..., ge=0.0, description="Mean absolute error [kWh]")
    rmse_kwh: float = Field(..., ge=0.0, description="Root mean squared error [kWh]")
    mape_pct: float = Field(..., ge=0.0, description="Mean absolute percentage error [%]")
    median_rel_err_pct: float = Field(..., description="Median relative error [%]")
