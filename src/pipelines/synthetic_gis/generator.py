"""
Synthetic ALKIS GeoDataFrame Generator.

Samples synthetic ALKIS-compliant building datasets from a validated
DistrictProfileOutput JSON or Pydantic instance, preserves metric polygon
geometries (including touching row-house clusters for TH buildings), exports
intermediate GeoParquet files, and optionally chains directly into
GisPreprocessor to emit a ScenarioArtifactContract.
"""

from __future__ import annotations

import logging
import math
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple, Union

import geopandas as gpd
import numpy as np
import pandas as pd
from pydantic import BaseModel, ConfigDict, Field, model_validator
from shapely.geometry import box

from src.core.constants import (
    ARCHETYPE_AREA_THRESHOLDS,
    CRS_METRIC,
    GRID_ORIGIN,
    GRID_SPACING_X,
    GRID_SPACING_Y,
    RESIDENTIAL_TABULA_ARCHETYPES,
    RETROFIT_LEVELS,
    TABULA_CLASSES,
    get_archetype_defaults,
)
from src.core.contracts import (
    ArchetypeStats,
    DistrictProfileOutput,
    EpochStats,
    ResidentialTypologyOutput,
    ScenarioArtifactContract,
)
from src.core.gis_loader import DataValidationError, resolve_area_thresholds
from src.core.tabula_geometry import TABULA_FACTORS
from src.pipelines.gis_preprocessing.preprocessor import (
    DG_TYPES,
    GisPreprocessor,
    GisPreprocessorConfig,
)

# Configure module-level logger
_log = logging.getLogger(__name__)

# Default output directory for generated synthetic GIS GeoParquet files
DEFAULT_SYNTHETIC_GIS_DIR: Path = Path("data") / "interim" / "filtered_gis"
DEFAULT_RETROFIT_SET: Set[int] = set(RETROFIT_LEVELS)


class SyntheticGisConfig(BaseModel):
    """Pydantic configuration controlling synthetic ALKIS district generation."""

    model_config = ConfigDict(extra="forbid", validate_assignment=True)

    n_buildings: int = Field(
        default=50,
        ge=1,
        description="Number of synthetic buildings to sample from the statistical profile",
    )  # Target building count
    district_name: str = Field(
        default="synthetic_district",
        min_length=1,
        description="Identifier prefix used for synthetic ALKIS building IDs and filenames",
    )  # District identifier prefix
    seed: Optional[int] = Field(
        default=42,
        description="Optional integer random seed for reproducible sampling",
    )  # RNG seed
    only_dg_supported: bool = Field(
        default=True,
        description="If True, restrict sampled archetypes/years to combinations supported by TABULA_FACTORS",
    )  # Restrict to DG-supported types/years
    default_retrofit: int = Field(
        default=0,
        description="Default TABULA retrofit level assigned to synthetic buildings (0, 1, or 2)",
    )  # Retrofit state
    include_solar_defaults: bool = Field(
        default=False,
        description="If True, populate solar_pvarea_value using ARCHETYPE_DEFAULTS pv_roof_ratio",
    )  # Optional synthetic PV roof area flag
    grid_origin: Tuple[float, float] = Field(
        default=GRID_ORIGIN,
        description="Metric (Easting, Northing) placement origin in EPSG:25832",
    )  # Placement origin [m]
    grid_spacing_x: float = Field(
        default=GRID_SPACING_X,
        gt=0.0,
        description="Minimum horizontal grid spacing in meters for detached buildings",
    )  # Grid x spacing [m]
    grid_spacing_y: float = Field(
        default=GRID_SPACING_Y,
        gt=0.0,
        description="Minimum vertical grid spacing in meters for detached buildings",
    )  # Grid y spacing [m]
    area_thresholds: Optional[Dict[str, float]] = Field(
        default=None,
        description="Optional override for ARCHETYPE_AREA_THRESHOLDS used when clamping sampled areas",
    )  # Optional area thresholds

    @model_validator(mode="after")
    def _validate_config(self) -> "SyntheticGisConfig":
        """
        Validate district_name, retrofit level, origin coordinates, and area thresholds.

        Params:
            None
        Returns:
            Validated SyntheticGisConfig instance
        Raises:
            ValueError: If any parameter is empty, non-finite, or unsupported
        """
        if len(self.district_name.strip()) == 0:
            _log.error("SyntheticGisConfig validation failed: district_name cannot be empty.")
            raise ValueError("district_name must be a non-empty string.")

        if self.default_retrofit not in DEFAULT_RETROFIT_SET:
            _log.error(f"Invalid default_retrofit={self.default_retrofit}.")
            raise ValueError(f"default_retrofit must be one of {sorted(DEFAULT_RETROFIT_SET)}.")

        if not all(math.isfinite(float(v)) for v in self.grid_origin):
            _log.error("SyntheticGisConfig validation failed: grid_origin must contain finite floats.")
            raise ValueError("grid_origin coordinates must be finite numbers.")

        if self.area_thresholds is not None:
            resolve_area_thresholds(self.area_thresholds)

        return self


class SyntheticGisGenerator:
    """
    Generates ALKIS-compliant synthetic GeoDataFrames from a DistrictProfileOutput contract
    and optionally feeds them directly through GisPreprocessor to produce DistrictGenerator scenarios.
    """

    def __init__(self, config: Optional[SyntheticGisConfig] = None) -> None:
        """
        Initialize the generator with a validated SyntheticGisConfig.

        Params:
            config: Optional SyntheticGisConfig instance (uses defaults if None)
        Returns:
            None
        Raises:
            DataValidationError: If config is provided but is not a SyntheticGisConfig instance
        """
        # Check input params
        if config is not None and not isinstance(config, SyntheticGisConfig):
            _log.error(f"Invalid config type: {type(config)}. Expected SyntheticGisConfig.")
            raise DataValidationError("config must be a SyntheticGisConfig instance or None.")

        self._config: SyntheticGisConfig = (
            config.model_copy(deep=True) if config is not None else SyntheticGisConfig()
        )  # Active generator configuration
        self._thresholds: Dict[str, float] = resolve_area_thresholds(
            self._config.area_thresholds
        )  # Footprint area bounds for deterministic archetype preservation

    # ------------------ Public Functions ------------------

    @property
    def config(self) -> SyntheticGisConfig:
        """
        Return a deep copy of the active SyntheticGisConfig.

        Params:
            None
        Returns:
            SyntheticGisConfig instance
        Raises:
            None
        """
        return self._config.model_copy(deep=True)

    def generate_geodataframe(
        self,
        profile: Union[DistrictProfileOutput, str, Path],
        output_parquet: Optional[Union[str, Path]] = None,
    ) -> gpd.GeoDataFrame:
        """
        Sample a synthetic ALKIS GeoDataFrame from a DistrictProfileOutput model or JSON file.

        Params:
            profile: DistrictProfileOutput instance or path to a saved profile JSON file
            output_parquet: Optional target .parquet path or directory to save the generated GeoDataFrame
        Returns:
            ALKIS-compliant GeoDataFrame projected in EPSG:25832
        Raises:
            FileNotFoundError: If a profile JSON path does not exist
            DataValidationError: If profile lacks valid residential_typology statistics
        """
        loaded_profile = self._resolve_profile(profile)
        typology = self._extract_residential_typology(loaded_profile)

        rng = np.random.default_rng(self._config.seed)
        sampled_specs = self._sample_building_specs(typology, rng)
        gdf = self._build_geodataframe(sampled_specs)

        if output_parquet is not None:
            self._export_geoparquet(gdf, output_parquet)

        _log.info(
            f"Generated {len(gdf)} synthetic ALKIS building(s) for '{self._config.district_name}'."
        )
        return gdf.copy()

    def generate_scenario(
        self,
        profile: Union[DistrictProfileOutput, str, Path],
        output_scenario: Union[str, Path],
        output_parquet: Optional[Union[str, Path]] = None,
        preprocessor_config: Optional[GisPreprocessorConfig] = None,
    ) -> ScenarioArtifactContract:
        """
        Generate a synthetic ALKIS GeoDataFrame and pass it through GisPreprocessor to emit a scenario.

        Params:
            profile: DistrictProfileOutput instance or path to a profile JSON file
            output_scenario: Destination .csv path for the DistrictGenerator scenario
            output_parquet: Optional destination .parquet path to persist the intermediate synthetic GIS data
            preprocessor_config: Optional GisPreprocessorConfig override
        Returns:
            Validated ScenarioArtifactContract with source_origin='synthetic_gis'
        Raises:
            FileNotFoundError: If profile JSON path does not exist
            DataValidationError: If generation or scenario preprocessing fails
        """
        gdf = self.generate_geodataframe(profile=profile, output_parquet=output_parquet)

        active_pre_cfg = (
            preprocessor_config.model_copy(deep=True)
            if preprocessor_config is not None
            else GisPreprocessorConfig(
                retrofit=self._config.default_retrofit,
                area_thresholds=self._config.area_thresholds,
            )
        )
        preprocessor = GisPreprocessor(config=active_pre_cfg)
        return preprocessor.create_scenario(
            input_path=gdf,
            output_scenario=output_scenario,
            source_origin="synthetic_gis",
        )

    # ------------------ Helper Functions ------------------

    # ------ profile loading and probability normalization helpers ------

    @staticmethod
    def _resolve_profile(
        profile: Union[DistrictProfileOutput, str, Path],
    ) -> DistrictProfileOutput:
        """
        Resolve a DistrictProfileOutput from an in-memory model or a JSON file path on disk.

        Params:
            profile: DistrictProfileOutput instance or path to JSON file
        Returns:
            Validated DistrictProfileOutput instance
        Raises:
            FileNotFoundError: If profile path does not exist
            DataValidationError: If profile has an unsupported type or fails validation
        """
        if isinstance(profile, DistrictProfileOutput):
            return profile.model_copy(deep=True)

        if isinstance(profile, (str, Path)):
            try:
                return DistrictProfileOutput.from_json_file(profile)
            except ValueError as exc:
                raise DataValidationError(str(exc)) from exc

        _log.error(f"Unsupported profile type: {type(profile)}.")
        raise DataValidationError("profile must be a DistrictProfileOutput or path to a JSON file.")

    @staticmethod
    def _extract_residential_typology(profile: DistrictProfileOutput) -> ResidentialTypologyOutput:
        """
        Extract and validate the 'residential_typology' module output from DistrictProfileOutput.

        Params:
            profile: Validated DistrictProfileOutput instance
        Returns:
            Validated ResidentialTypologyOutput instance
        Raises:
            DataValidationError: If residential_typology is absent or malformed
        """
        raw_mod = profile.modules.get("residential_typology")
        if raw_mod is None:
            _log.error("DistrictProfileOutput does not contain a 'residential_typology' module.")
            raise DataValidationError(
                "DistrictProfileOutput.modules must contain 'residential_typology'."
            )

        if isinstance(raw_mod, ResidentialTypologyOutput):
            return raw_mod

        try:
            return ResidentialTypologyOutput.model_validate(raw_mod)
        except Exception as exc:
            _log.error(f"Failed to validate 'residential_typology' module output: {exc}")
            raise DataValidationError(f"Invalid 'residential_typology' module: {exc}") from exc

    @staticmethod
    def _normalize_weights(weights: Dict[str, float]) -> Tuple[List[str], np.ndarray]:
        """
        Filter positive weights and normalize them to sum to 1.0.

        Params:
            weights: Mapping of category keys to non-negative probability weights
        Returns:
            Tuple of (ordered_keys, normalized_probability_array)
        Raises:
            DataValidationError: If no positive finite weights remain
        """
        clean_items = [
            (str(k), float(v))
            for k, v in weights.items()
            if v is not None and math.isfinite(float(v)) and float(v) > 0.0
        ]
        if len(clean_items) == 0:
            raise DataValidationError("Probability distribution contains no positive weights.")

        keys = [item[0] for item in clean_items]
        probs = np.array([item[1] for item in clean_items], dtype=float)
        probs = probs / probs.sum()
        return keys, probs

    # ------ stochastic building attribute sampling helpers ------

    def _sample_building_specs(
        self,
        typology: ResidentialTypologyOutput,
        rng: np.random.Generator,
    ) -> List[Dict[str, Any]]:
        """
        Sample n_buildings attribute dictionaries from the nested archetype -> epoch -> area profile.

        Params:
            typology: Validated ResidentialTypologyOutput model
            rng: NumPy random Generator instance
        Returns:
            List of sampled building attribute dictionaries
        Raises:
            DataValidationError: If no eligible archetypes or epochs exist for sampling
        """
        allowed_archetypes = DG_TYPES if self._config.only_dg_supported else RESIDENTIAL_TABULA_ARCHETYPES
        eligible_arch_weights: Dict[str, float] = {}
        eligible_epoch_tables: Dict[str, Dict[str, Tuple[int, int]]] = {}

        for arch, share in typology.archetype_distribution.items():
            arch_upper = str(arch).strip().upper()
            if arch_upper not in allowed_archetypes or arch not in typology.archetypes:
                continue

            epoch_ranges = self._get_eligible_epoch_ranges(arch_upper, typology.archetypes[arch])
            if len(epoch_ranges) > 0 and float(share) > 0.0:
                eligible_arch_weights[arch_upper] = float(share)
                eligible_epoch_tables[arch_upper] = epoch_ranges

        if len(eligible_arch_weights) == 0:
            _log.error("No eligible residential archetypes found in profile for synthetic generation.")
            raise DataValidationError(
                "Profile contains no eligible residential archetypes matching SyntheticGisConfig."
            )

        arch_keys, arch_probs = self._normalize_weights(eligible_arch_weights)
        sampled_archetypes = rng.choice(arch_keys, size=self._config.n_buildings, p=arch_probs)

        specs: List[Dict[str, Any]] = []
        for idx, arch in enumerate(sampled_archetypes):
            arch_str = str(arch)
            arch_stats = typology.archetypes[arch_str]
            epoch_ranges = eligible_epoch_tables[arch_str]

            epoch_weights = {
                ep: float(arch_stats.epoch_distribution.get(ep, 0.0))
                for ep in epoch_ranges
            }
            ep_keys, ep_probs = self._normalize_weights(epoch_weights)
            chosen_epoch = str(rng.choice(ep_keys, p=ep_probs))

            year_low, year_high = epoch_ranges[chosen_epoch]
            baujahr = int(rng.integers(year_low, year_high + 1))

            epoch_stats = arch_stats.epochs[chosen_epoch]
            area_m2 = self._sample_footprint_area(arch_str, epoch_stats, rng)
            func_code = self._sample_function_code(arch_str, arch_stats, rng)

            defaults = get_archetype_defaults(arch_str)
            record: Dict[str, Any] = {
                "identifier": f"SYNTH_{self._config.district_name.strip()}_{idx + 1:05d}",
                "gebaeudefunktion": func_code,
                "baujahr": baujahr,
                "grundflaeche": round(area_m2, 2),
                "grundflaeche_uom": "m2",
                "retrofit": self._config.default_retrofit,
                "target_archetype": arch_str,
                "anzahlDerOberirdischenGeschosse": defaults["anzahlDerOberirdischenGeschosse"],
                "dachform": defaults["dachform"],
                "bauweise": defaults["bauweise"],
            }
            if self._config.include_solar_defaults:
                record["solar_pvarea_value"] = round(area_m2 * float(defaults["pv_roof_ratio"]), 2)

            specs.append(record)

        return specs

    def _get_eligible_epoch_ranges(
        self,
        archetype: str,
        arch_stats: ArchetypeStats,
    ) -> Dict[str, Tuple[int, int]]:
        """
        Resolve valid (year_min, year_max) sampling intervals for each epoch present in arch_stats.

        Params:
            archetype: Uppercase TABULA archetype string
            arch_stats: ArchetypeStats from DistrictProfileOutput
        Returns:
            Dictionary mapping TABULA epoch code ('A'..'L') to inclusive (min_year, max_year) tuple
        Raises:
            None
        """
        supported_ranges: Dict[str, Tuple[int, int]] = {}
        dg_ranges = TABULA_FACTORS.get(archetype, ())

        for ep_key in arch_stats.epochs:
            clean_ep = str(ep_key).strip().upper()
            if clean_ep not in TABULA_CLASSES:
                continue

            ep_low, ep_high = TABULA_CLASSES[clean_ep]["range"]
            if self._config.only_dg_supported:
                if len(dg_ranges) == 0:
                    continue
                dg_min = min(f.year_start for f in dg_ranges)
                dg_max = max(f.year_end for f in dg_ranges)
                clipped_low = max(int(ep_low), int(dg_min))
                clipped_high = min(int(ep_high), int(dg_max))
                if clipped_low <= clipped_high:
                    supported_ranges[clean_ep] = (clipped_low, clipped_high)
            else:
                supported_ranges[clean_ep] = (int(ep_low), int(ep_high))

        return supported_ranges

    def _sample_footprint_area(
        self,
        archetype: str,
        epoch_stats: EpochStats,
        rng: np.random.Generator,
    ) -> float:
        """
        Sample a footprint area [m2] from EpochStats clipped strictly inside the archetype's area bounds.

        Params:
            archetype: Uppercase residential TABULA archetype
            epoch_stats: EpochStats containing footprint_area_m2 distribution
            rng: NumPy random Generator instance
        Returns:
            Sampled positive footprint area in m2
        Raises:
            None
        """
        stats = epoch_stats.footprint_area_m2
        arch_low, arch_high = self._get_archetype_area_bounds(archetype, stats.max_m2)

        sample_low = max(arch_low, float(stats.min_m2))
        sample_high = min(arch_high, float(stats.max_m2))
        if sample_low > sample_high:
            sample_low, sample_high = arch_low, arch_high

        if stats.std_m2 > 0.0 and sample_high > sample_low:
            raw_val = float(rng.normal(loc=stats.mean_m2, scale=stats.std_m2))
        else:
            raw_val = float(stats.mean_m2)

        return float(np.clip(raw_val, sample_low, sample_high))

    def _get_archetype_area_bounds(
        self,
        archetype: str,
        profile_max_m2: float,
    ) -> Tuple[float, float]:
        """
        Return inclusive [low, high] footprint area bounds ensuring deterministic archetype reclassification.

        Params:
            archetype: Residential TABULA archetype ('SFH', 'TH', 'MFH', 'AB', 'HH')
            profile_max_m2: Maximum observed footprint area in profile cell
        Returns:
            Tuple of (lower_bound_m2, upper_bound_m2)
        Raises:
            None
        """
        t = self._thresholds
        margin = 0.5

        if archetype in {"SFH", "TH"}:
            return max(10.0, float(t["aux_max_area"]) + margin), max(15.0, float(t["sfh_max_area"]) - margin)
        if archetype == "MFH":
            return float(t["sfh_max_area"]) + margin, float(t["mfh_max_area"]) - margin
        if archetype == "AB":
            return float(t["mfh_max_area"]) + margin, float(t["ab_max_area"]) - margin
        return float(t["ab_max_area"]) + margin, max(float(t["ab_max_area"]) + 500.0, float(profile_max_m2))

    @staticmethod
    def _sample_function_code(
        archetype: str,
        arch_stats: ArchetypeStats,
        rng: np.random.Generator,
    ) -> int:
        """
        Sample an ALKIS gebaeudefunktion code from arch_stats or fall back to ARCHETYPE_DEFAULTS.

        Params:
            archetype: Residential TABULA archetype string
            arch_stats: ArchetypeStats from profile
            rng: NumPy random Generator instance
        Returns:
            Integer ALKIS gebaeudefunktion code
        Raises:
            None
        """
        if len(arch_stats.alkis_function_code_shares) > 0:
            try:
                keys, probs = SyntheticGisGenerator._normalize_weights(
                    arch_stats.alkis_function_code_shares
                )
                return int(str(rng.choice(keys, p=probs)))
            except (DataValidationError, ValueError):
                pass

        return int(get_archetype_defaults(archetype)["default_gebaeudefunktion"])

    # ------ metric polygon layout and export helpers ------

    def _build_geodataframe(self, specs: List[Dict[str, Any]]) -> gpd.GeoDataFrame:
        """
        Construct metric building polygons for detached and touching TH buildings in EPSG:25832.

        Params:
            specs: List of sampled building attribute dictionaries
        Returns:
            GeoDataFrame in CRS_METRIC preserving target_archetype spatial topology
        Raises:
            DataValidationError: If specs is empty
        """
        if len(specs) == 0:
            raise DataValidationError("Cannot build GeoDataFrame from empty building specs.")

        th_indices = [idx for idx, item in enumerate(specs) if item["target_archetype"] == "TH"]
        non_th_indices = [idx for idx, item in enumerate(specs) if item["target_archetype"] != "TH"]

        geometries: List[Any] = [None] * len(specs)
        origin_x, origin_y = float(self._config.grid_origin[0]), float(self._config.grid_origin[1])

        # 1. Place non-TH buildings on an isolated metric grid (0 touching neighbors)
        next_north_y = origin_y
        if len(non_th_indices) > 0:
            non_th_geoms, max_y = self._place_detached_grid(
                areas=[float(specs[i]["grundflaeche"]) for i in non_th_indices],
                origin_x=origin_x,
                origin_y=origin_y,
            )
            for idx, geom in zip(non_th_indices, non_th_geoms):
                geometries[idx] = geom
            next_north_y = max_y + max(float(self._config.grid_spacing_y), 25.0)

        # 2. Place TH buildings in a 2-row touching cluster so each has touching_neighbors >= 2
        if len(th_indices) > 0:
            if len(th_indices) < 3:
                _log.warning(
                    f"Only {len(th_indices)} TH building(s) sampled; at least 3 are required "
                    f"for every TH polygon to have >= 2 touching neighbors under unified classification."
                )
            th_geoms = self._place_touching_th_cluster(
                areas=[float(specs[i]["grundflaeche"]) for i in th_indices],
                origin_x=origin_x,
                origin_y=next_north_y,
            )
            for idx, geom in zip(th_indices, th_geoms):
                geometries[idx] = geom

        # Strip helper key before building the ALKIS GeoDataFrame
        clean_records = [
            {k: v for k, v in item.items() if k != "target_archetype"}
            for item in specs
        ]
        return gpd.GeoDataFrame(clean_records, geometry=geometries, crs=CRS_METRIC)

    def _place_detached_grid(
        self,
        areas: List[float],
        origin_x: float,
        origin_y: float,
    ) -> Tuple[List[Any], float]:
        """
        Arrange detached rectangular footprints on a spaced grid with zero touching neighbors.

        Params:
            areas: List of positive footprint areas in m2
            origin_x: Starting Easting in meters
            origin_y: Starting Northing in meters
        Returns:
            Tuple of (list_of_shapely_boxes, maximum_northing_y)
        Raises:
            None
        """
        aspect = 1.25
        dims = [(math.sqrt(a * aspect), a / math.sqrt(a * aspect)) for a in areas]
        max_w = max(w for w, _ in dims)
        max_d = max(d for _, d in dims)

        step_x = max(float(self._config.grid_spacing_x), max_w + 6.0)
        step_y = max(float(self._config.grid_spacing_y), max_d + 6.0)
        n_cols = max(1, int(math.ceil(math.sqrt(len(areas)))))

        geoms: List[Any] = []
        max_y = origin_y
        for pos, (w, d) in enumerate(dims):
            row_idx = pos // n_cols
            col_idx = pos % n_cols
            x0 = origin_x + col_idx * step_x
            y0 = origin_y + row_idx * step_y
            geoms.append(box(x0, y0, x0 + w, y0 + d))
            max_y = max(max_y, y0 + d)

        return geoms, max_y

    @staticmethod
    def _place_touching_th_cluster(
        areas: List[float],
        origin_x: float,
        origin_y: float,
    ) -> List[Any]:
        """
        Arrange TH footprints in a two-row touching block so every building has >= 2 neighbors for N >= 3.

        Params:
            areas: List of positive TH footprint areas in m2
            origin_x: Starting Easting in meters
            origin_y: Starting Northing in meters
        Returns:
            List of Shapely box geometries aligned to areas
        Raises:
            None
        """
        n = len(areas)
        # Uniform shared width ensures exact edge contact across both rows without overlaps
        shared_w = math.sqrt(float(np.median(areas)))
        depths = [a / shared_w for a in areas]

        n_row0 = (n + 1) // 2
        row0_depths = depths[:n_row0]
        row1_depths = depths[n_row0:]

        # Shared horizontal seam y_mid separates row 0 (south) and row 1 (north)
        y_mid = origin_y + max(row0_depths)

        geoms: List[Any] = []
        for idx, d in enumerate(row0_depths):
            x0 = origin_x + idx * shared_w
            geoms.append(box(x0, y_mid - d, x0 + shared_w, y_mid))

        # Offset odd-count second row by half a width so end buildings in row 0 touch row 1
        row1_offset = (0.5 * shared_w) if (n % 2 == 1 and len(row1_depths) > 0) else 0.0
        for idx, d in enumerate(row1_depths):
            x0 = origin_x + row1_offset + idx * shared_w
            geoms.append(box(x0, y_mid, x0 + shared_w, y_mid + d))

        return geoms

    def _export_geoparquet(
        self,
        gdf: gpd.GeoDataFrame,
        output_parquet: Union[str, Path],
    ) -> Path:
        """
        Persist a generated synthetic GeoDataFrame to a GeoParquet file on disk.

        Params:
            gdf: Synthetic GeoDataFrame in EPSG:25832
            output_parquet: Target .parquet path or directory path
        Returns:
            Resolved Path of the written GeoParquet file
        Raises:
            DataValidationError: If output_parquet is invalid
        """
        if not isinstance(output_parquet, (str, Path)) or len(str(output_parquet).strip()) == 0:
            raise DataValidationError("output_parquet must be a non-empty string or Path.")

        resolved = Path(output_parquet).expanduser().resolve()
        if resolved.suffix == "":
            resolved.mkdir(parents=True, exist_ok=True)
            safe_name = self._config.district_name.strip().lower().replace(" ", "_")
            resolved = resolved / f"{safe_name}_synthetic.parquet"
        elif resolved.suffix.lower() == ".parquet":
            resolved.parent.mkdir(parents=True, exist_ok=True)
        else:
            raise DataValidationError(f"output_parquet must end with '.parquet', got {resolved.suffix!r}.")

        gdf.to_parquet(resolved, index=False)
        _log.info(f"Exported synthetic ALKIS GeoParquet ({len(gdf)} buildings) to {resolved}")
        return resolved
