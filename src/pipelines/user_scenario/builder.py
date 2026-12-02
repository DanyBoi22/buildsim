"""
Parametric User Scenario Builder.

Allows users (and FastAPI web forms) to compose DistrictGenerator scenarios
directly from structured building group specifications without requiring GIS
input files. Validates archetypes, TABULA construction years, retrofit levels,
area back-calculation, and PV fractions against src.core constants and
src.core.tabula_geometry, emitting the identical 18-column scenario CSV and
ScenarioArtifactContract used by the GIS pipelines.
"""

from __future__ import annotations

import logging
import math
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple, Union

import pandas as pd
from pydantic import BaseModel, ConfigDict, Field, model_validator

from src.core.constants import (
    RESIDENTIAL_TABULA_ARCHETYPES,
    RETROFIT_LEVELS,
    TABULA_CLASSES,
    get_tabula_metadata,
    map_tabula_epoch,
)
from src.core.contracts import (
    SCENARIO_COLUMNS,
    ScenarioArtifactContract,
)
from src.core.gis_loader import DataValidationError
from src.core.tabula_geometry import TABULA_FACTORS, calculate_dg_area, get_tabula_factors

# Configure module-level logger
_log = logging.getLogger(__name__)

# Default output directory aligned with gis_preprocessing
DEFAULT_USER_SCENARIOS_DIR: Path = Path("data") / "interim" / "scenarios"

# Supported DistrictGenerator residential archetypes and retrofit levels
DG_TYPES: Set[str] = RESIDENTIAL_TABULA_ARCHETYPES & set(TABULA_FACTORS.keys())
VALID_RETROFIT_LEVELS: Set[int] = set(RETROFIT_LEVELS)


class BuildingGroupSpec(BaseModel):
    """Parametric specification for one homogeneous group of N buildings in a user scenario."""

    model_config = ConfigDict(extra="forbid", validate_assignment=True)

    count: int = Field(default=1, ge=1, description="Number of identical buildings to generate in this group")
    building: str = Field(..., description="DistrictGenerator TABULA archetype ('SFH', 'TH', 'MFH', or 'AB')")

    # Construction age: supply either exact year OR TABULA epoch ('A'..'L')
    year: Optional[int] = Field(default=None, description="Exact construction year (Baujahr)")
    tabula_epoch: Optional[str] = Field(
        default=None,
        description="Optional TABULA age class ('A'..'L'); resolves representative year when year is None",
    )  # Alternative epoch selector

    # Area sizing: supply either direct DG reference area OR real footprint area (back-calculated via TABULA)
    reference_area_m2: Optional[float] = Field(
        default=None,
        gt=0.0,
        description="Direct DistrictGenerator reference floor area [m2]",
    )  # Direct DG 'area' [m2]
    real_ground_area_m2: Optional[float] = Field(
        default=None,
        gt=0.0,
        description="Real building footprint area [m2] converted to DG area via tabula_geometry.calculate_dg_area",
    )  # Footprint area [m2]

    # Building physics & technology parameters
    retrofit: int = Field(default=0, description="TABULA retrofit level (0, 1, or 2)")
    construction_type: int = Field(default=2, description="DistrictGenerator construction type code")
    night_setback: int = Field(default=0, ge=0, le=1, description="Night setback flag (0 or 1)")
    heater: str = Field(default="HP", min_length=1, description="Space heating system identifier")
    dhw_heater: str = Field(default="EH_DHW", min_length=1, description="Domestic hot water system identifier")
    cooling: int = Field(default=0, ge=0, le=1, description="Cooling flag (0 or 1)")
    ev: int = Field(default=0, ge=0, description="Electric vehicle count or flag")
    f_tes: float = Field(default=35.0, ge=0.0, description="Thermal energy storage sizing factor")
    f_bat: float = Field(default=1.0, ge=0.0, description="Battery storage sizing factor")
    f_pv1: float = Field(default=0.0, ge=0.0, le=1.0, description="PV roof fraction on side 1 [0..1]")
    f_pv2: float = Field(default=0.0, ge=0.0, le=1.0, description="PV roof fraction on side 2 [0..1]")
    pv_area_m2: Optional[float] = Field(
        default=None,
        ge=0.0,
        description="Optional total usable PV roof area [m2] converted to f_PV1 using TABULA roof area",
    )  # Optional absolute PV area [m2]
    f_stc: float = Field(default=0.0, ge=0.0, le=1.0, description="Solar thermal collector roof fraction [0..1]")
    gamma_pv: float = Field(
        default=0.0,
        ge=-180.0,
        le=180.0,
        description="PV azimuth angle in degrees [-180, 180] (0 = south)",
    )  # PV azimuth [deg]
    ev_charging: str = Field(default="on_demand", min_length=1, description="EV charging strategy")
    label_prefix: Optional[str] = Field(
        default=None,
        description="Optional custom identifier prefix recorded in preprocessing report",
    )  # Optional group ID prefix

    @model_validator(mode="after")
    def _validate_spec(self) -> "BuildingGroupSpec":
        """
        Validate archetype, year/epoch resolution against TABULA_FACTORS, area exclusivity, retrofit, and PV.

        Params:
            None
        Returns:
            Validated BuildingGroupSpec instance
        Raises:
            ValueError: If any parameter violates TABULA geometry coverage or physical bounds
        """
        clean_type = self.building.strip().upper()
        if clean_type not in DG_TYPES:
            _log.error(f"Unsupported building archetype '{self.building}'. Expected one of {sorted(DG_TYPES)}.")
            raise ValueError(f"building must be one of {sorted(DG_TYPES)}.")
        object.__setattr__(self, "building", clean_type)

        # Resolve construction year from either exact year or tabula_epoch
        if (self.year is None) == (self.tabula_epoch is None):
            raise ValueError("Provide exactly one of 'year' or 'tabula_epoch'.")

        if self.tabula_epoch is not None:
            clean_epoch = self.tabula_epoch.strip().upper()
            if clean_epoch not in TABULA_CLASSES:
                raise ValueError(f"Invalid tabula_epoch '{self.tabula_epoch}'. Expected A through L.")
            resolved_year = int(get_tabula_metadata(clean_epoch)["year"])
            object.__setattr__(self, "tabula_epoch", clean_epoch)
        else:
            resolved_year = int(self.year)  # type: ignore[arg-type]

        # Enforce TABULA geometry coverage via untouched tabula_geometry.get_tabula_factors
        get_tabula_factors(clean_type, resolved_year)

        # Enforce exactly one area sizing input
        if (self.reference_area_m2 is None) == (self.real_ground_area_m2 is None):
            raise ValueError("Provide exactly one of 'reference_area_m2' or 'real_ground_area_m2'.")

        if self.retrofit not in VALID_RETROFIT_LEVELS:
            raise ValueError(f"retrofit must be one of {sorted(VALID_RETROFIT_LEVELS)}.")

        if self.pv_area_m2 is not None and (self.f_pv1 > 0.0 or self.f_pv2 > 0.0):
            raise ValueError("Specify either 'pv_area_m2' or ('f_pv1'/'f_pv2'), not both.")

        if self.f_pv1 + self.f_pv2 > 1.000001:
            raise ValueError(f"Sum of f_pv1 ({self.f_pv1}) and f_pv2 ({self.f_pv2}) cannot exceed 1.0.")

        return self

    # ------------------ Public Functions ------------------

    def resolve_year(self) -> int:
        """
        Return the validated construction year integer for this building group.

        Params:
            None
        Returns:
            Integer construction year supported by TABULA_FACTORS
        Raises:
            ValueError: If neither year nor tabula_epoch is configured
        """
        if self.year is not None:
            return int(self.year)
        if self.tabula_epoch is not None:
            return int(get_tabula_metadata(self.tabula_epoch)["year"])
        raise ValueError("BuildingGroupSpec must define either year or tabula_epoch.")


class UserScenarioRequest(BaseModel):
    """Top-level Pydantic request contract for building a parametric user scenario."""

    model_config = ConfigDict(extra="forbid", validate_assignment=True)

    scenario_name: str = Field(
        ...,
        min_length=1,
        description="Scenario name stem (e.g., 'custom_mfh_study')",
    )  # Output scenario stem
    buildings: List[BuildingGroupSpec] = Field(
        ...,
        min_length=1,
        description="Non-empty list of BuildingGroupSpec definitions to expand into scenario rows",
    )  # Building group definitions

    @model_validator(mode="after")
    def _validate_name(self) -> "UserScenarioRequest":
        """
        Ensure scenario_name is stripped and contains no path separators.

        Params:
            None
        Returns:
            Validated UserScenarioRequest instance
        Raises:
            ValueError: If scenario_name is blank or contains directory separators
        """
        clean_name = self.scenario_name.strip()
        if len(clean_name) == 0 or "/" in clean_name or "\\" in clean_name:
            raise ValueError("scenario_name must be a non-empty filename stem without path separators.")
        object.__setattr__(self, "scenario_name", clean_name)
        return self


class UserScenarioBuilder:
    """
    Builds validated DistrictGenerator scenario CSVs and sidecar report CSVs directly from
    UserScenarioRequest specifications without requiring GIS files.
    """

    def __init__(self, output_dir: Path = DEFAULT_USER_SCENARIOS_DIR) -> None:
        """
        Initialize the scenario builder with a default output directory.

        Params:
            output_dir: Default directory where generated scenario CSVs are written
        Returns:
            None
        Raises:
            DataValidationError: If output_dir is invalid
        """
        # Check input params
        if output_dir is None or not isinstance(output_dir, (str, Path)) or len(str(output_dir).strip()) == 0:
            _log.error("Invalid output_dir passed to UserScenarioBuilder.")
            raise DataValidationError("output_dir must be a non-empty string or Path.")

        self._output_dir: Path = Path(output_dir)  # Default scenario output directory

    # ------------------ Public Functions ------------------

    @property
    def output_dir(self) -> Path:
        """
        Return the configured default output directory Path.

        Params:
            None
        Returns:
            Path instance
        Raises:
            None
        """
        return Path(self._output_dir)

    def build_dataframes(
        self,
        request: UserScenarioRequest,
    ) -> Tuple[pd.DataFrame, pd.DataFrame]:
        """
        Expand a validated UserScenarioRequest into scenario and preprocessing report DataFrames.

        Params:
            request: Validated UserScenarioRequest instance
        Returns:
            Tuple of (scenario_df, report_df) matching SCENARIO_COLUMNS
        Raises:
            DataValidationError: If request is invalid or PV area exceeds calculated TABULA roof area
        """
        # Check input params
        if request is None or not isinstance(request, UserScenarioRequest):
            _log.error(f"Invalid request type: {type(request)}. Expected UserScenarioRequest.")
            raise DataValidationError("request must be a UserScenarioRequest instance.")

        scenario_rows: List[Dict[str, Any]] = []
        report_rows: List[Dict[str, Any]] = []

        for group_idx, spec in enumerate(request.buildings):
            for copy_idx in range(spec.count):
                dg_id = len(scenario_rows)
                s_row, r_row = self._expand_single_building(
                    dg_id=dg_id,
                    group_idx=group_idx,
                    copy_idx=copy_idx,
                    scenario_name=request.scenario_name,
                    spec=spec,
                )
                scenario_rows.append(s_row)
                report_rows.append(r_row)

        _log.info(
            f"Built parametric scenario '{request.scenario_name}' with {len(scenario_rows)} building(s)."
        )
        return pd.DataFrame(scenario_rows, columns=SCENARIO_COLUMNS), pd.DataFrame(report_rows)

    def create_scenario(
        self,
        request: UserScenarioRequest,
        output_scenario: Optional[Union[str, Path]] = None,
    ) -> ScenarioArtifactContract:
        """
        Build and persist a parametric DistrictGenerator scenario CSV, sidecar report CSV, and contract.

        Params:
            request: Validated UserScenarioRequest instance
            output_scenario: Optional explicit destination .csv path or directory overriding self._output_dir
        Returns:
            Validated ScenarioArtifactContract with source_origin='user_scenario'
        Raises:
            DataValidationError: If request or output_scenario fails validation
        """
        scenario_df, report_df = self.build_dataframes(request)
        resolved_output = self._resolve_output_path(request.scenario_name, output_scenario)

        resolved_output.parent.mkdir(parents=True, exist_ok=True)
        scenario_df.to_csv(resolved_output, sep=";", index=False, encoding="utf-8")

        report_path = resolved_output.with_name(
            resolved_output.stem + "_preprocessing_report.csv"
        )
        report_df.to_csv(report_path, sep=";", index=False, encoding="utf-8")

        _log.info(f"Exported user scenario CSV ({len(scenario_df)} buildings) to {resolved_output}")
        _log.info(f"Exported user scenario report to {report_path}")

        return ScenarioArtifactContract(
            scenario_name=resolved_output.stem,
            scenario_csv_path=resolved_output,
            report_csv_path=report_path,
            source_origin="user_scenario",
            building_count=len(scenario_df),
        )

    # ------------------ Helper Functions ------------------

    def _resolve_output_path(
        self,
        scenario_name: str,
        output_scenario: Optional[Union[str, Path]],
    ) -> Path:
        """
        Resolve target CSV path from explicit file/directory path or default output_dir.

        Params:
            scenario_name: Clean scenario stem from UserScenarioRequest
            output_scenario: Optional explicit .csv path or directory path
        Returns:
            Resolved destination Path ending in '.csv'
        Raises:
            DataValidationError: If output_scenario has an invalid extension
        """
        if output_scenario is None:
            return (self._output_dir / f"{scenario_name}.csv").expanduser().resolve()

        if not isinstance(output_scenario, (str, Path)) or len(str(output_scenario).strip()) == 0:
            raise DataValidationError("output_scenario must be a non-empty string, Path, or None.")

        resolved = Path(output_scenario).expanduser().resolve()
        if resolved.suffix.lower() == ".csv":
            return resolved
        if resolved.suffix == "":
            return resolved / f"{scenario_name}.csv"

        raise DataValidationError(f"output_scenario must end with '.csv', got {resolved.suffix!r}.")

    @staticmethod
    def _expand_single_building(
        dg_id: int,
        group_idx: int,
        copy_idx: int,
        scenario_name: str,
        spec: BuildingGroupSpec,
    ) -> Tuple[Dict[str, Any], Dict[str, Any]]:
        """
        Resolve TABULA geometry factors, PV fractions, and scenario/report rows for one building.

        Params:
            dg_id: Contiguous 0-based DistrictGenerator ID
            group_idx: 0-based index of the BuildingGroupSpec within request.buildings
            copy_idx: 0-based copy index within the group
            scenario_name: Scenario stem string
            spec: Validated BuildingGroupSpec
        Returns:
            Tuple of (scenario_row_dict, report_row_dict)
        Raises:
            DataValidationError: If pv_area_m2 exceeds TABULA-calculated roof area
        """
        year = spec.resolve_year()
        factors = get_tabula_factors(spec.building, year)

        # Compute DG area, roof area, and implied real ground area consistently with tabula_geometry.py
        if spec.real_ground_area_m2 is not None:
            dg_area, dg_roof_area, ground_factor = calculate_dg_area(
                building_type=spec.building,
                year=year,
                real_ground_area_m2=float(spec.real_ground_area_m2),
            )
            real_ground_area = float(spec.real_ground_area_m2)
        else:
            dg_area = float(spec.reference_area_m2)  # type: ignore[arg-type]
            ground_factor = float(factors.ground_factor)
            dg_roof_area = dg_area * float(factors.roof_factor)
            real_ground_area = dg_area * ground_factor

        # Compute PV roof fractions
        if spec.pv_area_m2 is not None:
            pv_total = float(spec.pv_area_m2)
            if pv_total > dg_roof_area * 1.000001:
                raise DataValidationError(
                    f"Group {group_idx} ({spec.building}, {year}): pv_area_m2 ({pv_total:.2f} m2) "
                    f"exceeds TABULA roof area ({dg_roof_area:.2f} m2)."
                )
            f_pv1 = pv_total / dg_roof_area if dg_roof_area > 0.0 else 0.0
            f_pv2 = 0.0
            pv_side1, pv_side2 = pv_total, 0.0
        else:
            f_pv1 = float(spec.f_pv1)
            f_pv2 = float(spec.f_pv2)
            pv_side1 = f_pv1 * dg_roof_area
            pv_side2 = f_pv2 * dg_roof_area
            pv_total = pv_side1 + pv_side2

        prefix = spec.label_prefix.strip() if spec.label_prefix else f"USER_{scenario_name}_G{group_idx + 1}"
        identifier = f"{prefix}_{copy_idx + 1:04d}"

        scenario_row: Dict[str, Any] = {
            "id": dg_id,
            "building": spec.building,
            "year": year,
            "retrofit": spec.retrofit,
            "construction_type": spec.construction_type,
            "night_setback": spec.night_setback,
            "area": round(dg_area, 6),
            "heater": spec.heater,
            "dhw_heater": spec.dhw_heater,
            "cooling": spec.cooling,
            "EV": spec.ev,
            "f_TES": spec.f_tes,
            "f_BAT": spec.f_bat,
            "f_PV1": round(f_pv1, 8),
            "f_PV2": round(f_pv2, 8),
            "f_STC": spec.f_stc,
            "gamma_PV": spec.gamma_pv,
            "ev_charging": spec.ev_charging,
        }

        report_row: Dict[str, Any] = {
            "dg_id": dg_id,
            "gis_identifier": identifier,
            "building": spec.building,
            "tabula_epoch": map_tabula_epoch(year),
            "year": year,
            "retrofit": spec.retrofit,
            "real_ground_area_m2": round(real_ground_area, 4),
            "tabula_ground_factor": ground_factor,
            "dg_area_m2": dg_area,
            "tabula_roof_factor": float(factors.roof_factor),
            "dg_roof_area_m2": dg_roof_area,
            "pv_area_side1_m2": pv_side1,
            "pv_area_side2_m2": pv_side2,
            "pv_area_total_m2": pv_total,
            "f_PV1": f_pv1,
            "f_PV2": f_pv2,
            "gamma_PV": spec.gamma_pv,
        }
        return scenario_row, report_row
