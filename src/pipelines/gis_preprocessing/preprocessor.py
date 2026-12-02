"""
GIS -> DistrictGenerator Scenario Preprocessor.

Converts real-world or synthetic ALKIS GIS building datasets into a validated
DistrictGenerator scenario CSV, accompanying preprocessing report CSV, and
ScenarioArtifactContract.

Unified Standard:
    - All GIS loading, CRS standardization (EPSG:25832), border clipping, and
      schema/completeness filtering are delegated to src.core.gis_loader.ALKISDataLoader.
    - All building archetype and epoch classification uses the single shared standard
      in src.core.gis_loader.annotate_tabula_columns and src.core.constants.
    - Geometry back-calculation delegates to src.core.tabula_geometry.calculate_dg_area:
          dg_area = real_ground_area / TABULA_ground_factor
          f_PV1   = pv_side1 / dg_roof_area
          f_PV2   = pv_side2 / dg_roof_area
    - Residential buildings classified as HH, AB outside 1860-1978, or TH before 1860
      are skipped with a warning; any unmapped, unclassified, or invalid building
      aborts the run strictly.
"""

from __future__ import annotations

import logging
import math
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple, Union

import geopandas as gpd
import pandas as pd
from pydantic import BaseModel, ConfigDict, Field, model_validator
from shapely.geometry import Polygon

from src.core.constants import (
    CRS_WGS84,
    MINIMUM_GDF_COLUMNS,
    RESIDENTIAL_TABULA_ARCHETYPES,
    RETROFIT_LEVELS,
    WOHNGEBAEUDE_CODES,
)
from src.core.contracts import (
    SCENARIO_COLUMNS,
    ScenarioArtifactContract,
)
from src.core.gis_loader import (
    ALKISDataLoader,
    DataFilterConfig,
    DataValidationError,
    annotate_tabula_columns,
    resolve_area_thresholds,
)
from src.core.tabula_geometry import TABULA_FACTORS, calculate_dg_area

# Configure module-level logger
_log = logging.getLogger(__name__)

# Default output directory for generated DistrictGenerator scenarios
DEFAULT_SCENARIOS_DIR: Path = Path("data") / "interim" / "scenarios"

# Supported DistrictGenerator residential archetypes derived from shared constants and TABULA geometry
DG_TYPES: Set[str] = RESIDENTIAL_TABULA_ARCHETYPES & set(TABULA_FACTORS.keys())

# Residential archetypes classified by ALKIS/TABULA but unsupported by DistrictGenerator geometry (HH)
SKIPPED_RESIDENTIAL_ARCHETYPES: Set[str] = RESIDENTIAL_TABULA_ARCHETYPES - DG_TYPES

# Valid retrofit level set from centralized constants
VALID_RETROFIT_LEVELS: Set[int] = set(RETROFIT_LEVELS)

# Allowed scenario origin labels for ScenarioArtifactContract
VALID_SOURCE_ORIGINS: Set[str] = {"gis_preprocessing", "synthetic_gis", "user_scenario", "external"}


class GisPreprocessorConfig(BaseModel):
    """Pydantic configuration for ALKIS-to-DistrictGenerator scenario preprocessing."""

    model_config = ConfigDict(extra="forbid", validate_assignment=True)

    # Optional GIS attribute column names for solar PV and orientation
    pv_field: str = Field(
        default="solar_pvarea_value",
        description="Optional GIS column for total usable PV roof area in m2",
    )  # Total PV area column [m2]
    pv_side1_field: Optional[str] = Field(
        default=None,
        description="Optional GIS column for PV area on roof side 1 in m2",
    )  # Roof side 1 PV area column [m2]
    pv_side2_field: Optional[str] = Field(
        default=None,
        description="Optional GIS column for PV area on roof side 2 in m2",
    )  # Roof side 2 PV area column [m2]
    gamma_field: Optional[str] = Field(
        default=None,
        description="Optional GIS column for PV roof azimuth angle in degrees [-180, 180]",
    )  # PV azimuth column [deg]

    # Unsupported legacy selector retained only to fail explicitly when requested
    gml_layer: Optional[str] = Field(
        default=None,
        description="Unsupported GML layer selector; passing a value raises NotImplementedError",
    )  # Explicitly unsupported option

    # Shared loader and TABULA classification overrides
    filter_config: Optional[DataFilterConfig] = Field(
        default=None,
        description="Optional DataFilterConfig override for ALKISDataLoader",
    )  # Custom upfront GIS filter rules
    area_thresholds: Optional[Dict[str, float]] = Field(
        default=None,
        description="Optional override for ARCHETYPE_AREA_THRESHOLDS",
    )  # Custom TABULA footprint thresholds

    # DistrictGenerator scenario default parameters
    retrofit: int = Field(default=0, description="Default TABULA retrofit level (0, 1, or 2)")
    construction_type: int = Field(default=2, description="DistrictGenerator construction type code")
    night_setback: int = Field(default=0, description="Night setback flag (0 or 1)")
    heater: str = Field(default="HP", description="Space heating system identifier")
    dhw_heater: str = Field(default="EH_DHW", description="Domestic hot water system identifier")
    cooling: int = Field(default=0, description="Cooling flag (0 or 1)")
    ev: int = Field(default=0, description="Electric vehicle count or flag")
    f_tes: float = Field(default=35.0, description="Thermal energy storage sizing factor")
    f_bat: float = Field(default=1.0, description="Battery storage sizing factor")
    f_stc: float = Field(default=0.0, description="Solar thermal collector roof fraction")
    ev_charging: str = Field(default="on_demand", description="EV charging strategy identifier")
    default_gamma_pv: float = Field(
        default=0.0,
        description="Default PV azimuth angle in degrees [-180, 180] (0 = south)",
    )  # Default PV azimuth [deg]

    @model_validator(mode="after")
    def _validate_config(self) -> "GisPreprocessorConfig":
        """
        Validate unsupported options, retrofit level, PV side field pairing, and numeric bounds.

        Params:
            None
        Returns:
            Validated GisPreprocessorConfig instance
        Raises:
            NotImplementedError: If gml_layer is provided
            ValueError: If any configuration field is invalid or out of bounds
        """
        if self.gml_layer is not None:
            _log.error(f"GisPreprocessorConfig rejected unsupported gml_layer={self.gml_layer!r}.")
            raise NotImplementedError("gml_layer is not supported in GisPreprocessor.")

        if self.retrofit not in VALID_RETROFIT_LEVELS:
            _log.error(
                f"Invalid default retrofit={self.retrofit}. Expected one of {sorted(VALID_RETROFIT_LEVELS)}."
            )
            raise ValueError(f"retrofit must be one of {sorted(VALID_RETROFIT_LEVELS)}.")

        if (self.pv_side1_field is None) != (self.pv_side2_field is None):
            _log.error("pv_side1_field and pv_side2_field must either both be set or both be None.")
            raise ValueError("pv_side1_field and pv_side2_field must be configured together.")

        if not math.isfinite(self.default_gamma_pv) or not (-180.0 <= self.default_gamma_pv <= 180.0):
            _log.error(f"Invalid default_gamma_pv={self.default_gamma_pv}.")
            raise ValueError("default_gamma_pv must be between -180.0 and 180.0 degrees.")

        if self.area_thresholds is not None:
            resolve_area_thresholds(self.area_thresholds)

        return self


class GisPreprocessor:
    """
    Preprocesses ALKIS GIS building datasets into DistrictGenerator scenario CSVs using the
    shared ALKISDataLoader, centralized TABULA constants, TEASER/TABULA geometry factors,
    and ScenarioArtifactContract output interface.
    """

    def __init__(self, config: Optional[GisPreprocessorConfig] = None) -> None:
        """
        Initialize the GIS preprocessor with a validated GisPreprocessorConfig.

        Params:
            config: Optional GisPreprocessorConfig instance (uses defaults if None)
        Returns:
            None
        Raises:
            DataValidationError: If config is provided but is not a GisPreprocessorConfig instance
        """
        # Check input params
        if config is not None and not isinstance(config, GisPreprocessorConfig):
            _log.error(f"Invalid config type: {type(config)}. Expected GisPreprocessorConfig.")
            raise DataValidationError("config must be a GisPreprocessorConfig instance or None.")

        self._config: GisPreprocessorConfig = (
            config.model_copy(deep=True) if config is not None else GisPreprocessorConfig()
        )  # Active preprocessing configuration

    # ------------------ Public Functions ------------------

    @property
    def config(self) -> GisPreprocessorConfig:
        """
        Return a deep copy of the active GisPreprocessorConfig.

        Params:
            None
        Returns:
            GisPreprocessorConfig instance
        Raises:
            None
        """
        return self._config.model_copy(deep=True)

    def prepare_scenario_dataframes(
        self,
        input_path: Union[str, Path, gpd.GeoDataFrame],
        border_polygon: Optional[Union[Polygon, List[Tuple[float, float]]]] = None,
        border_crs: str = CRS_WGS84,
    ) -> Tuple[pd.DataFrame, pd.DataFrame]:
        """
        Load, filter, classify, and calibrate GIS buildings into scenario and report DataFrames.

        Params:
            input_path: GIS file path (.parquet, .geojson, .gpkg, .shp, .gml) or in-memory GeoDataFrame
            border_polygon: Optional Shapely Polygon or coordinate list for spatial clipping
            border_crs: CRS string of border_polygon (default 'EPSG:4326')
        Returns:
            Tuple of (scenario_df, report_df)
        Raises:
            NotImplementedError: If an .xml file or gml_layer is requested
            DataLoadError: If the GIS file cannot be read
            DataValidationError: If any building is unmapped/unclassified, has invalid attributes/PV,
                or zero supported buildings remain after skipping HH / unsupported AB / TH years
        """
        # 1. Load via shared ALKISDataLoader and classify via single unified TABULA standard
        annotated_gdf = self._load_and_classify_gis(
            source=input_path,
            border_polygon=border_polygon,
            border_crs=border_crs,
        )

        # 2. Build DistrictGenerator scenario and report rows
        rows: List[Dict[str, Any]] = []
        report_rows: List[Dict[str, Any]] = []
        skipped_count = 0

        for _, row in annotated_gdf.iterrows():
            identifier = str(row.get("identifier", "<ohne ID>"))
            building_type = self._get_classified_building_type(row, identifier)
            year = self._get_year(row, identifier)

            # Skip HH, AB outside 1860-1978, and TH before 1860 with warning
            if not self._is_supported_by_dg_tabula(building_type, year, identifier):
                skipped_count += 1
                continue

            dg_id = len(rows)
            scenario_row, report_row = self._build_building_rows(
                dg_id=dg_id,
                row=row,
                building_type=building_type,
                year=year,
                identifier=identifier,
            )
            rows.append(scenario_row)
            report_rows.append(report_row)

        if len(rows) == 0:
            _log.error(
                f"Zero supported buildings remained for DistrictGenerator scenario "
                f"(skipped {skipped_count} unsupported residential building(s))."
            )
            raise DataValidationError(
                "No supported buildings remained for DistrictGenerator scenario generation."
            )

        _log.info(
            f"Prepared {len(rows)} DistrictGenerator building(s) "
            f"(skipped {skipped_count} unsupported residential building(s))."
        )
        return pd.DataFrame(rows, columns=SCENARIO_COLUMNS), pd.DataFrame(report_rows)

    def create_scenario(
        self,
        input_path: Union[str, Path, gpd.GeoDataFrame],
        output_scenario: Optional[Union[str, Path]] = None,
        border_polygon: Optional[Union[Polygon, List[Tuple[float, float]]]] = None,
        border_crs: str = CRS_WGS84,
        source_origin: str = "gis_preprocessing",
    ) -> ScenarioArtifactContract:
        """
        Process a GIS dataset, export the scenario CSV and report CSV, and return ScenarioArtifactContract.

        Params:
            input_path: GIS file path or in-memory GeoDataFrame
            output_scenario: Target .csv path, target directory, or None (defaults to data/interim/scenarios/)
            border_polygon: Optional Shapely Polygon or coordinate list for spatial clipping
            border_crs: CRS string of border_polygon (default 'EPSG:4326')
            source_origin: Producing pipeline identifier recorded in ScenarioArtifactContract
        Returns:
            Validated ScenarioArtifactContract linking scenario CSV and preprocessing report CSV
        Raises:
            NotImplementedError: If an .xml file or gml_layer is requested
            DataLoadError: If the input file does not exist or cannot be read
            DataValidationError: If output_scenario, source_origin, or building records fail validation
        """
        # Check input params
        if source_origin not in VALID_SOURCE_ORIGINS:
            _log.error(
                f"Invalid source_origin={source_origin!r}. Expected one of {sorted(VALID_SOURCE_ORIGINS)}."
            )
            raise DataValidationError(
                f"source_origin must be one of {sorted(VALID_SOURCE_ORIGINS)}."
            )

        resolved_output = self._resolve_output_scenario_path(
            input_path=input_path,
            output_scenario=output_scenario,
        )

        # Prepare validated scenario and report tables
        scenario_df, report_df = self.prepare_scenario_dataframes(
            input_path=input_path,
            border_polygon=border_polygon,
            border_crs=border_crs,
        )

        # Write scenario CSV and accompanying preprocessing report CSV
        resolved_output.parent.mkdir(parents=True, exist_ok=True)
        scenario_df.to_csv(resolved_output, sep=";", index=False, encoding="utf-8")

        report_path = resolved_output.with_name(
            resolved_output.stem + "_preprocessing_report.csv"
        )
        report_df.to_csv(report_path, sep=";", index=False, encoding="utf-8")

        _log.info(f"Exported {len(scenario_df)} building(s) to {resolved_output}")
        _log.info(f"Exported preprocessing report to {report_path}")

        return ScenarioArtifactContract(
            scenario_name=resolved_output.stem,
            scenario_csv_path=resolved_output,
            report_csv_path=report_path,
            source_origin=source_origin,
            building_count=len(scenario_df),
        )

    # ------------------ Helper Functions ------------------

    # ------ path resolution and GIS loading helpers ------

    @staticmethod
    def _resolve_output_scenario_path(
        input_path: Union[str, Path, gpd.GeoDataFrame],
        output_scenario: Optional[Union[str, Path]],
    ) -> Path:
        """
        Resolve the destination .csv path from an explicit file path, directory path, or default scenarios dir.

        Params:
            input_path: GIS file path or in-memory GeoDataFrame
            output_scenario: Explicit .csv path, directory path, or None
        Returns:
            Resolved destination Path ending in '.csv'
        Raises:
            DataValidationError: If output_scenario is invalid or missing a filename for GeoDataFrame input
        """
        if output_scenario is None:
            if isinstance(input_path, (str, Path)):
                stem = Path(input_path).stem
                return (DEFAULT_SCENARIOS_DIR / f"{stem}_dg.csv").expanduser().resolve()
            _log.error("output_scenario (.csv path) is required when input_path is a GeoDataFrame.")
            raise DataValidationError(
                "output_scenario must specify a .csv file path when input_path is an in-memory GeoDataFrame."
            )

        if not isinstance(output_scenario, (str, Path)) or len(str(output_scenario).strip()) == 0:
            _log.error("Invalid output_scenario passed to _resolve_output_scenario_path.")
            raise DataValidationError("output_scenario must be a non-empty string, Path, or None.")

        resolved = Path(output_scenario).expanduser().resolve()
        if resolved.suffix.lower() == ".csv":
            return resolved

        if resolved.suffix == "":
            if isinstance(input_path, (str, Path)):
                stem = Path(input_path).stem
                return resolved / f"{stem}_dg.csv"
            _log.error("Directory output_scenario cannot infer scenario filename from in-memory GeoDataFrame.")
            raise DataValidationError(
                "Provide an explicit .csv path in output_scenario when input_path is a GeoDataFrame."
            )

        _log.error(f"Invalid output_scenario suffix {resolved.suffix!r}: expected '.csv'.")
        raise DataValidationError(f"output_scenario must end with '.csv', got {resolved.suffix!r}.")

    def _build_alkis_loader(self) -> ALKISDataLoader:
        """
        Build an ALKISDataLoader configured with MINIMUM_GDF_COLUMNS and optional PV/retrofit/gamma fields.

        Params:
            None
        Returns:
            Configured ALKISDataLoader instance
        Raises:
            DataValidationError: If custom filter_config omits required ALKIS columns
        """
        # Collect optional columns preserved when present without enforcing non-null completeness
        optional_cols: List[str] = ["retrofit"]
        for col in (
            self._config.pv_field,
            self._config.pv_side1_field,
            self._config.pv_side2_field,
            self._config.gamma_field,
        ):
            if col is not None and len(col.strip()) > 0 and col.strip() not in optional_cols:
                optional_cols.append(col.strip())

        if self._config.filter_config is not None:
            base_cfg = self._config.filter_config.model_copy(deep=True)
            missing_core = sorted(MINIMUM_GDF_COLUMNS - set(base_cfg.keep_columns))
            if len(missing_core) > 0:
                _log.error(f"Custom filter_config is missing required ALKIS columns: {missing_core}")
                raise DataValidationError(
                    f"filter_config.keep_columns must include all MINIMUM_GDF_COLUMNS: missing {missing_core}."
                )
            merged_optional = list(dict.fromkeys(list(base_cfg.optional_columns) + optional_cols))
            base_cfg.optional_columns = merged_optional
            active_cfg = base_cfg
        else:
            active_cfg = DataFilterConfig(
                keep_columns=sorted(MINIMUM_GDF_COLUMNS),
                optional_columns=optional_cols,
                allowed_function_codes=set(WOHNGEBAEUDE_CODES),
                drop_incomplete_rows=True,
            )

        return ALKISDataLoader(filter_config=active_cfg)

    def _load_and_classify_gis(
        self,
        source: Union[str, Path, gpd.GeoDataFrame],
        border_polygon: Optional[Union[Polygon, List[Tuple[float, float]]]],
        border_crs: str,
    ) -> gpd.GeoDataFrame:
        """
        Delegate GIS loading to ALKISDataLoader and classify all buildings via annotate_tabula_columns.

        Params:
            source: GIS file path or in-memory GeoDataFrame
            border_polygon: Optional district boundary polygon or coordinate list
            border_crs: CRS string of border_polygon
        Returns:
            TABULA-annotated GeoDataFrame in EPSG:25832
        Raises:
            NotImplementedError: If .xml or gml_layer is requested
            DataLoadError: If reading the GIS file fails
            DataValidationError: If filtering or strict TABULA classification fails
        """
        resolved_source: Union[Path, gpd.GeoDataFrame] = (
            Path(source).expanduser().resolve() if isinstance(source, (str, Path)) else source
        )
        loader = self._build_alkis_loader()
        filtered_gdf, _, _ = loader.load(
            source=resolved_source,
            border_polygon=border_polygon,
            border_crs=border_crs,
            gml_layer=self._config.gml_layer,
        )
        return annotate_tabula_columns(
            filtered_gdf,
            thresholds=self._config.area_thresholds,
            strict=True,
        )

    # ------ per-building validation and TABULA support helpers ------

    @staticmethod
    def _get_classified_building_type(row: pd.Series, identifier: str) -> str:
        """
        Extract and strictly validate the unified TABULA archetype assigned to a building row.

        Params:
            row: Annotated building Series containing 'tabula_archetype'
            identifier: Building identifier for error reporting
        Returns:
            Validated residential TABULA archetype string ('SFH', 'TH', 'MFH', 'AB', or 'HH')
        Raises:
            DataValidationError: If building type is missing, unmapped, or not a residential TABULA archetype
        """
        raw_type = row.get("tabula_archetype")
        if raw_type is None or GisPreprocessor._is_nan(raw_type):
            _log.error(f"Building '{identifier}' has no classified tabula_archetype.")
            raise DataValidationError(f"Building '{identifier}': unclassified building type.")

        building_type = str(raw_type).strip().upper()
        if building_type not in RESIDENTIAL_TABULA_ARCHETYPES:
            _log.error(
                f"Building '{identifier}' has unsupported/unmapped archetype '{building_type}' "
                f"(gebaeudefunktion={row.get('gebaeudefunktion')!r}). Aborting run."
            )
            raise DataValidationError(
                f"Building '{identifier}': unmapped or non-residential archetype '{building_type}'."
            )

        return building_type

    @staticmethod
    def _is_supported_by_dg_tabula(building_type: str, year: int, identifier: str) -> bool:
        """
        Check whether a residential TABULA archetype and construction year are supported by TABULA_FACTORS.
        Logs a warning and returns False for HH, AB outside 1860-1978, and TH before 1860.

        Params:
            building_type: Validated residential TABULA archetype ('SFH', 'TH', 'MFH', 'AB', 'HH')
            year: Validated construction year integer
            identifier: Building identifier for warning messages
        Returns:
            True if supported by src.core.tabula_geometry.TABULA_FACTORS, False if skipped with warning
        Raises:
            None
        """
        if building_type in SKIPPED_RESIDENTIAL_ARCHETYPES:
            _log.warning(
                f"Skipping building '{identifier}': archetype '{building_type}' is not supported by DistrictGenerator."
            )
            return False

        supported_ranges = TABULA_FACTORS.get(building_type, ())
        is_year_covered = any(
            factor.year_start <= year <= factor.year_end for factor in supported_ranges
        )
        if not is_year_covered:
            min_yr = min(f.year_start for f in supported_ranges)
            max_yr = max(f.year_end for f in supported_ranges)
            _log.warning(
                f"Skipping building '{identifier}': archetype '{building_type}' with baujahr={year} "
                f"is outside supported TABULA geometry range [{min_yr}, {max_yr}]."
            )
            return False

        return True

    def _build_building_rows(
        self,
        dg_id: int,
        row: pd.Series,
        building_type: str,
        year: int,
        identifier: str,
    ) -> Tuple[Dict[str, Any], Dict[str, Any]]:
        """
        Calculate TABULA back-scaled DG area and PV fractions for one validated building.

        Params:
            dg_id: Contiguous 0-based DistrictGenerator building ID
            row: Annotated GIS building Series
            building_type: Supported DG residential archetype ('SFH', 'TH', 'MFH', 'AB')
            year: Validated construction year integer
            identifier: GIS building identifier string
        Returns:
            Tuple of (scenario_row_dict, report_row_dict)
        Raises:
            DataValidationError: If footprint area, retrofit, PV area/factors, or gamma_PV are invalid
        """
        real_ground_area = self._get_positive_number(row, "grundflaeche", "Grundfläche", identifier)
        retrofit = self._get_retrofit(row, identifier)

        dg_area, dg_roof_area, ground_factor = calculate_dg_area(
            building_type=building_type,
            year=year,
            real_ground_area_m2=real_ground_area,
        )

        pv_side1, pv_side2, pv_total = self._get_pv_areas(row)
        f_pv1, f_pv2 = self._compute_pv_fractions(
            pv_side1=pv_side1,
            pv_side2=pv_side2,
            pv_total=pv_total,
            dg_roof_area=dg_roof_area,
            dg_id=dg_id,
            identifier=identifier,
        )
        gamma_pv = self._get_gamma(row, identifier)

        scenario_row: Dict[str, Any] = {
            "id": dg_id,
            "building": building_type,
            "year": year,
            "retrofit": retrofit,
            "construction_type": self._config.construction_type,
            "night_setback": self._config.night_setback,
            "area": round(dg_area, 6),
            "heater": self._config.heater,
            "dhw_heater": self._config.dhw_heater,
            "cooling": self._config.cooling,
            "EV": self._config.ev,
            "f_TES": self._config.f_tes,
            "f_BAT": self._config.f_bat,
            "f_PV1": round(f_pv1, 8),
            "f_PV2": round(f_pv2, 8),
            "f_STC": self._config.f_stc,
            "gamma_PV": gamma_pv,
            "ev_charging": self._config.ev_charging,
        }

        report_row: Dict[str, Any] = {
            "dg_id": dg_id,
            "gis_identifier": identifier,
            "building": building_type,
            "tabula_epoch": str(row.get("tabula_epoch", "")),
            "year": year,
            "retrofit": retrofit,
            "real_ground_area_m2": real_ground_area,
            "tabula_ground_factor": ground_factor,
            "dg_area_m2": dg_area,
            "tabula_roof_factor": dg_roof_area / dg_area,
            "dg_roof_area_m2": dg_roof_area,
            "pv_area_side1_m2": pv_side1,
            "pv_area_side2_m2": pv_side2,
            "pv_area_total_m2": pv_total,
            "f_PV1": f_pv1,
            "f_PV2": f_pv2,
            "gamma_PV": gamma_pv,
        }
        return scenario_row, report_row

    # ------ scalar attribute parsers ------

    @staticmethod
    def _get_year(row: pd.Series, identifier: str) -> int:
        """
        Parse and validate the building construction year from 'baujahr'.

        Params:
            row: Building Series
            identifier: Building identifier for error reporting
        Returns:
            Integer construction year in [0, 2100]
        Raises:
            DataValidationError: If baujahr is missing, non-numeric, or outside [0, 2100]
        """
        value = row.get("baujahr")
        if value is None or GisPreprocessor._is_nan(value):
            _log.error(f"Building '{identifier}': baujahr is missing.")
            raise DataValidationError(f"Building '{identifier}': baujahr is missing.")

        try:
            year = int(round(float(value)))
        except (TypeError, ValueError) as exc:
            _log.error(f"Building '{identifier}': invalid baujahr={value!r}.")
            raise DataValidationError(f"Building '{identifier}': invalid baujahr={value!r}.") from exc

        if year < 0 or year > 2100:
            _log.error(f"Building '{identifier}': baujahr={year} is out of valid bounds [0, 2100].")
            raise DataValidationError(f"Building '{identifier}': invalid baujahr={year}.")

        return year

    @staticmethod
    def _get_positive_number(row: pd.Series, column: str, label: str, identifier: str) -> float:
        """
        Parse and validate a strictly positive finite float attribute from a building row.

        Params:
            row: Building Series
            column: Source column name
            label: Human-readable field label for error messages
            identifier: Building identifier for error reporting
        Returns:
            Positive finite float value
        Raises:
            DataValidationError: If column is missing, null, non-numeric, or <= 0
        """
        if column not in row.index:
            raise DataValidationError(f"Missing GIS column: '{column}'.")

        value = row.get(column)
        if value is None or GisPreprocessor._is_nan(value):
            raise DataValidationError(f"Building '{identifier}': {label} is missing.")

        try:
            result = float(value)
        except (TypeError, ValueError) as exc:
            raise DataValidationError(
                f"Building '{identifier}': {label} is not numeric ({value!r})."
            ) from exc

        if not math.isfinite(result) or result <= 0.0:
            raise DataValidationError(f"Building '{identifier}': {label} must be > 0.")

        return result

    def _get_retrofit(self, row: pd.Series, identifier: str) -> int:
        """
        Parse and validate the building retrofit level against src.core.constants.RETROFIT_LEVELS.

        Params:
            row: Building Series
            identifier: Building identifier for error reporting
        Returns:
            Integer retrofit level in RETROFIT_LEVELS (0, 1, or 2)
        Raises:
            DataValidationError: If retrofit value is non-numeric or not in RETROFIT_LEVELS
        """
        value = row.get("retrofit")
        if value is None or self._is_nan(value):
            return self._config.retrofit

        try:
            numeric_val = float(value)
            if not math.isfinite(numeric_val) or not numeric_val.is_integer():
                raise ValueError("Non-integer retrofit value")
            retrofit_level = int(numeric_val)
        except (TypeError, ValueError) as exc:
            _log.error(f"Building '{identifier}': invalid retrofit value {value!r}.")
            raise DataValidationError(
                f"Building '{identifier}': invalid retrofit value {value!r}."
            ) from exc

        if retrofit_level not in VALID_RETROFIT_LEVELS:
            _log.error(
                f"Building '{identifier}': retrofit={retrofit_level} not in {sorted(VALID_RETROFIT_LEVELS)}."
            )
            raise DataValidationError(
                f"Building '{identifier}': retrofit={retrofit_level} must be one of {sorted(VALID_RETROFIT_LEVELS)}."
            )

        return retrofit_level

    def _get_pv_areas(self, row: pd.Series) -> Tuple[float, float, float]:
        """
        Read optional PV roof areas for side 1 and side 2 (or assign total PV area to side 1).

        Params:
            row: Building Series
        Returns:
            Tuple of (pv_side1_m2, pv_side2_m2, pv_total_m2)
        Raises:
            DataValidationError: If any present PV column value is non-numeric or negative
        """
        side1_col = self._config.pv_side1_field
        side2_col = self._config.pv_side2_field

        if side1_col is not None and side2_col is not None:
            side1 = self._get_optional_nonnegative(row, side1_col)
            side2 = self._get_optional_nonnegative(row, side2_col)
            return side1, side2, side1 + side2

        total = self._get_optional_nonnegative(row, self._config.pv_field)
        return total, 0.0, total

    @staticmethod
    def _get_optional_nonnegative(row: pd.Series, column: str) -> float:
        """
        Parse an optional non-negative float value from a building row, returning 0.0 when absent or null.

        Params:
            row: Building Series
            column: Column name to read
        Returns:
            Non-negative finite float (0.0 if missing or NaN)
        Raises:
            DataValidationError: If value is non-numeric, non-finite, or negative
        """
        if column not in row.index:
            return 0.0

        value = row.get(column)
        if value is None or GisPreprocessor._is_nan(value):
            return 0.0

        try:
            result = float(value)
        except (TypeError, ValueError) as exc:
            raise DataValidationError(
                f"GIS column '{column}' contains an invalid value: {value!r}."
            ) from exc

        if not math.isfinite(result) or result < 0.0:
            raise DataValidationError(f"GIS column '{column}' must be >= 0.")

        return result

    @staticmethod
    def _compute_pv_fractions(
        pv_side1: float,
        pv_side2: float,
        pv_total: float,
        dg_roof_area: float,
        dg_id: int,
        identifier: str,
    ) -> Tuple[float, float]:
        """
        Calculate and validate DistrictGenerator roof PV fractions f_PV1 and f_PV2.

        Params:
            pv_side1: Usable PV area on roof side 1 in m2
            pv_side2: Usable PV area on roof side 2 in m2
            pv_total: Total usable PV area in m2
            dg_roof_area: TABULA-generated roof area in m2
            dg_id: Assigned DistrictGenerator building ID
            identifier: Building identifier for error messages
        Returns:
            Tuple of (f_PV1, f_PV2)
        Raises:
            DataValidationError: If PV area is negative, exceeds dg_roof_area, or yields invalid fractions
        """
        if pv_total < 0.0:
            raise DataValidationError(
                f"Building {dg_id} ('{identifier}'): PV area cannot be negative."
            )

        if pv_total > dg_roof_area * 1.000001:
            raise DataValidationError(
                f"Building {dg_id} ('{identifier}'): available PV area ({pv_total:.2f} m2) "
                f"exceeds DG-generated roof area ({dg_roof_area:.2f} m2)."
            )

        f_pv1 = pv_side1 / dg_roof_area if dg_roof_area > 0.0 else 0.0
        f_pv2 = pv_side2 / dg_roof_area if dg_roof_area > 0.0 else 0.0

        if f_pv1 < 0.0 or f_pv2 < 0.0 or f_pv1 + f_pv2 > 1.000001:
            raise DataValidationError(
                f"Building {dg_id} ('{identifier}'): invalid PV fractions "
                f"f_PV1={f_pv1:.6f}, f_PV2={f_pv2:.6f}."
            )

        return f_pv1, f_pv2

    def _get_gamma(self, row: pd.Series, identifier: str) -> float:
        """
        Parse and validate optional PV azimuth angle gamma_PV in [-180, 180] degrees.

        Params:
            row: Building Series
            identifier: Building identifier for error messages
        Returns:
            PV azimuth angle in degrees
        Raises:
            DataValidationError: If gamma_field value is non-numeric or outside [-180, 180]
        """
        gamma_col = self._config.gamma_field
        if gamma_col is None or gamma_col not in row.index:
            return self._config.default_gamma_pv

        value = row.get(gamma_col)
        if value is None or self._is_nan(value):
            return self._config.default_gamma_pv

        try:
            gamma = float(value)
        except (TypeError, ValueError) as exc:
            raise DataValidationError(
                f"Building '{identifier}': invalid PV azimuth value {value!r}."
            ) from exc

        if not math.isfinite(gamma) or gamma < -180.0 or gamma > 180.0:
            raise DataValidationError(
                f"Building '{identifier}': gamma_PV must be between -180 and +180 degrees."
            )

        return gamma

    @staticmethod
    def _is_nan(value: Any) -> bool:
        """
        Safely evaluate whether a scalar value is NaN/NA.

        Params:
            value: Arbitrary scalar value
        Returns:
            True if value is pandas NA/NaN, otherwise False
        Raises:
            None
        """
        try:
            return bool(pd.isna(value))
        except (TypeError, ValueError):
            return False
