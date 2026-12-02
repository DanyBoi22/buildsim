"""
ALKIS Residential District Statistical Profiler.

Extracts a validated Pydantic DistrictProfileOutput (archetype distribution,
conditional TABULA epoch distribution, and nested footprint area statistics)
from ALKIS building datasets using the shared src.core loader and constants.
"""

from __future__ import annotations

import logging
from abc import ABC, abstractmethod
from pathlib import Path
from typing import Dict, List, Optional, Tuple, Union

import geopandas as gpd
import numpy as np
import pandas as pd
from shapely.geometry import Polygon

from src.core.constants import CRS_WGS84
from src.core.contracts import (
    ArchetypeStats,
    AreaDistributionStats,
    DistrictProfileOutput,
    EpochStats,
    ModuleOutputModel,
    ResidentialTypologyOutput,
)
from src.core.gis_loader import (
    ALKISDataLoader,
    DataFilterConfig,
    DataValidationError,
    annotate_tabula_columns,
    compute_touching_neighbors,
    resolve_area_thresholds,
)

# Configure module-level logger
_log = logging.getLogger(__name__)

# Default directory for persisted DistrictProfileOutput JSON artifacts
DEFAULT_PROFILES_DIR: Path = Path("data") / "interim" / "profiles"


class BaseAnalyzerModule(ABC):
    """Abstract base interface for pluggable district statistical analysis modules."""

    # ------------------ Public Functions ------------------

    @property
    @abstractmethod
    def module_name(self) -> str:
        """
        Return the unique key under which this module's output is stored in DistrictProfileOutput.modules.

        Params:
            None
        Returns:
            Unique string identifier for the module
        Raises:
            NotImplementedError: If not implemented by concrete subclass
        """

    @abstractmethod
    def analyze(
        self,
        gdf: gpd.GeoDataFrame,
        border_gdf: Optional[gpd.GeoDataFrame] = None,
    ) -> ModuleOutputModel:
        """
        Execute statistical analysis on a filtered ALKIS GeoDataFrame and return a validated Pydantic model.

        Params:
            gdf: Filtered GeoDataFrame of buildings in target metric CRS
            border_gdf: Optional single-row GeoDataFrame defining the district border
        Returns:
            Validated ModuleOutputModel subclass instance
        Raises:
            DataValidationError: If input GeoDataFrame is invalid or missing required columns
        """


class ResidentialTabulaModule(BaseAnalyzerModule):
    """
    Analyzes filtered ALKIS buildings to extract:
    1. Distribution of TABULA building archetypes (SFH, TH, MFH, AB, HH).
    2. Conditional distribution of TABULA construction epochs (A-L) per archetype.
    3. Nested footprint area (grundflaeche m2) distribution per archetype and epoch.
    """

    def __init__(self, area_thresholds: Optional[Dict[str, float]] = None) -> None:
        """
        Initialize the TABULA analyzer with optional custom footprint area thresholds.

        Params:
            area_thresholds: Optional dictionary overriding ARCHETYPE_AREA_THRESHOLDS
        Returns:
            None
        Raises:
            DataValidationError: If area_thresholds is invalid or missing required keys
        """
        self._thresholds: Dict[str, float] = resolve_area_thresholds(
            area_thresholds
        )  # Footprint and adjacency thresholds in meters/m2

    # ------------------ Public Functions ------------------

    @property
    def module_name(self) -> str:
        """
        Return the unique identifier for the residential TABULA typology module.

        Params:
            None
        Returns:
            Module identifier string 'residential_typology'
        Raises:
            None
        """
        return "residential_typology"

    def analyze(
        self,
        gdf: gpd.GeoDataFrame,
        border_gdf: Optional[gpd.GeoDataFrame] = None,
    ) -> ResidentialTypologyOutput:
        """
        Classify buildings into TABULA archetypes and epochs and compute nested area distributions.

        Params:
            gdf: Filtered GeoDataFrame containing gebaeudefunktion, baujahr, grundflaeche, and geometry
            border_gdf: Optional district border GeoDataFrame
        Returns:
            Validated ResidentialTypologyOutput Pydantic model
        Raises:
            DataValidationError: If gdf is empty or missing required columns
        """
        # Check input params
        if gdf is None or not isinstance(gdf, gpd.GeoDataFrame) or len(gdf) == 0:
            _log.error("Cannot run ResidentialTabulaModule.analyze: gdf must be a non-empty GeoDataFrame.")
            raise DataValidationError("gdf must be a non-empty GeoDataFrame.")

        # 1. Annotate copy of GeoDataFrame via shared src.core.gis_loader helper
        annotated_gdf = self._annotate_tabula_columns(gdf)

        # 2. Compute marginal archetype distribution and nested archetype -> epoch -> area profiles
        total_buildings = len(annotated_gdf)
        arch_counts = annotated_gdf["tabula_archetype"].value_counts()
        archetype_distribution = {
            str(arch): round(float(cnt / total_buildings), 4)
            for arch, cnt in arch_counts.items()
        }

        archetypes_dict: Dict[str, ArchetypeStats] = {}
        for arch in arch_counts.index:
            sub_arch = annotated_gdf[annotated_gdf["tabula_archetype"] == arch]
            archetypes_dict[str(arch)] = self._build_single_archetype_stats(
                sub_arch=sub_arch,
                total_buildings=total_buildings,
            )

        return ResidentialTypologyOutput(
            total_buildings_analyzed=total_buildings,
            archetype_distribution=archetype_distribution,
            archetypes=archetypes_dict,
        )

    # ------------------ Helper Functions ------------------

    def _annotate_tabula_columns(self, gdf: gpd.GeoDataFrame) -> gpd.GeoDataFrame:
        """
        Annotate GeoDataFrame with neighbor counts, tabula_archetype, and tabula_epoch via shared helper.

        Params:
            gdf: Input GeoDataFrame of valid buildings
        Returns:
            Annotated copy of the GeoDataFrame
        Raises:
            DataValidationError: If gdf is invalid, empty, or missing required columns
        """
        return annotate_tabula_columns(gdf, thresholds=self._thresholds)

    def _compute_touching_neighbors(self, gdf: gpd.GeoDataFrame) -> pd.Series:
        """
        Count adjacent building polygons within self._thresholds['adjacency_buffer_m'] via shared helper.

        Params:
            gdf: GeoDataFrame with valid metric polygon geometries
        Returns:
            Integer Series of touching neighbor counts aligned to gdf.index
        Raises:
            DataValidationError: If gdf is invalid or empty
        """
        return compute_touching_neighbors(
            gdf,
            adjacency_buffer_m=float(self._thresholds["adjacency_buffer_m"]),
        )

    def _build_single_archetype_stats(
        self,
        sub_arch: gpd.GeoDataFrame,
        total_buildings: int,
    ) -> ArchetypeStats:
        """
        Compute conditional function code shares, epoch probabilities, and nested area stats for one archetype.

        Params:
            sub_arch: Subset GeoDataFrame for a single TABULA archetype
            total_buildings: Total number of analyzed buildings in the district
        Returns:
            Validated ArchetypeStats Pydantic model
        Raises:
            DataValidationError: If sub_arch is empty or total_buildings <= 0
        """
        # Check input params
        if sub_arch is None or not isinstance(sub_arch, gpd.GeoDataFrame) or len(sub_arch) == 0:
            raise DataValidationError("sub_arch must be a non-empty GeoDataFrame.")

        if total_buildings <= 0:
            raise DataValidationError("total_buildings must be positive.")

        n_arch = len(sub_arch)

        # Conditional ALKIS function code probabilities P(Code | Archetype)
        valid_codes = sub_arch["gebaeudefunktion"].dropna()
        code_counts = valid_codes.value_counts()
        code_shares = {
            str(int(code)): round(float(cnt / len(valid_codes)), 4)
            for code, cnt in code_counts.items()
        }

        # Conditional epoch distribution P(Epoch | Archetype) and nested EpochStats
        epoch_counts = sub_arch["tabula_epoch"].value_counts()
        epoch_distribution: Dict[str, float] = {}
        epochs_nested: Dict[str, EpochStats] = {}

        for epoch_label, ep_cnt in epoch_counts.items():
            ep_key = str(epoch_label)
            share_in_arch = round(float(ep_cnt / n_arch), 4)
            epoch_distribution[ep_key] = share_in_arch

            sub_epoch = sub_arch[sub_arch["tabula_epoch"] == epoch_label]
            area_values = sub_epoch["grundflaeche"].to_numpy(dtype=float)
            epochs_nested[ep_key] = EpochStats(
                count=int(ep_cnt),
                share_within_archetype=share_in_arch,
                footprint_area_m2=self._compute_area_stats(area_values),
            )

        return ArchetypeStats(
            count=n_arch,
            share_of_buildings=round(float(n_arch / total_buildings), 4),
            alkis_function_code_shares=code_shares,
            epoch_distribution=epoch_distribution,
            epochs=epochs_nested,
        )

    @staticmethod
    def _compute_area_stats(values: np.ndarray) -> AreaDistributionStats:
        """
        Calculate parametric and empirical quantile statistics for a 1D array of footprint areas.

        Params:
            values: 1D numpy array of positive footprint areas in m2
        Returns:
            Validated AreaDistributionStats Pydantic model
        Raises:
            DataValidationError: If values is None, not an ndarray, or contains no positive finite numbers
        """
        # Check input params
        if values is None or not isinstance(values, np.ndarray):
            _log.error("Invalid values passed to _compute_area_stats: expected numpy.ndarray.")
            raise DataValidationError("values must be a numpy.ndarray.")

        clean = values[np.isfinite(values) & (values > 0.0)]
        n = len(clean)
        if n == 0:
            _log.error("No positive finite footprint area values available for _compute_area_stats.")
            raise DataValidationError("values must contain at least one positive finite number.")

        q_min, q_25, q_50, q_75, q_max = np.percentile(clean, [0, 25, 50, 75, 100])
        mean_val = float(np.mean(clean))
        std_val = float(np.std(clean, ddof=1)) if n > 1 else 0.0

        return AreaDistributionStats(
            count=int(n),
            mean_m2=round(mean_val, 2),
            std_m2=round(std_val, 2),
            min_m2=round(float(q_min), 2),
            p25_m2=round(float(q_25), 2),
            p50_median_m2=round(float(q_50), 2),
            p75_m2=round(float(q_75), 2),
            max_m2=round(float(q_max), 2),
        )


class DistrictProfilerPipeline:
    """
    Modular pipeline orchestrator that runs ALKISDataLoader and registered BaseAnalyzerModule
    plugins to produce a validated DistrictProfileOutput contract.
    """

    def __init__(self, loader: Optional[ALKISDataLoader] = None) -> None:
        """
        Initialize the profiler pipeline with an ALKISDataLoader instance.

        Params:
            loader: Optional custom ALKISDataLoader (creates default residential loader if None)
        Returns:
            None
        Raises:
            DataValidationError: If loader is provided but is not an ALKISDataLoader instance
        """
        # Check input params
        if loader is not None and not isinstance(loader, ALKISDataLoader):
            _log.error(f"Expected ALKISDataLoader or None, got {type(loader)}.")
            raise DataValidationError("loader must be an ALKISDataLoader instance or None.")

        self._loader: ALKISDataLoader = loader or ALKISDataLoader()  # Configured data loader
        self._modules: List[BaseAnalyzerModule] = []                 # Registered analyzer plugins

    # ------------------ Public Functions ------------------

    @property
    def loader(self) -> ALKISDataLoader:
        """
        Return the configured ALKISDataLoader instance.

        Params:
            None
        Returns:
            ALKISDataLoader instance
        Raises:
            None
        """
        return self._loader

    @property
    def modules(self) -> List[BaseAnalyzerModule]:
        """
        Return a shallow copy of the registered analyzer modules list.

        Params:
            None
        Returns:
            List of BaseAnalyzerModule instances
        Raises:
            None
        """
        return list(self._modules)

    def register_module(self, module: BaseAnalyzerModule) -> "DistrictProfilerPipeline":
        """
        Register a pluggable BaseAnalyzerModule to be executed during pipeline runs.

        Params:
            module: Concrete instance of BaseAnalyzerModule
        Returns:
            Self (DistrictProfilerPipeline) for method chaining
        Raises:
            TypeError: If module is None or not a BaseAnalyzerModule instance
        """
        # Check input params
        if module is None or not isinstance(module, BaseAnalyzerModule):
            _log.error(f"Expected instance of BaseAnalyzerModule, got {type(module)}.")
            raise TypeError(f"Expected instance of BaseAnalyzerModule, got {type(module)}.")

        self._modules.append(module)
        return self

    @classmethod
    def create_default_pipeline(
        cls,
        filter_config: Optional[DataFilterConfig] = None,
        area_thresholds: Optional[Dict[str, float]] = None,
    ) -> "DistrictProfilerPipeline":
        """
        Construct the default residential profiler pipeline with ResidentialTabulaModule registered.

        Params:
            filter_config: Optional custom DataFilterConfig passed to ALKISDataLoader
            area_thresholds: Optional custom thresholds passed to ResidentialTabulaModule
        Returns:
            Configured DistrictProfilerPipeline instance
        Raises:
            DataValidationError: If filter_config or area_thresholds are invalid
        """
        pipeline = cls(loader=ALKISDataLoader(filter_config=filter_config))
        pipeline.register_module(ResidentialTabulaModule(area_thresholds=area_thresholds))
        return pipeline

    def run(
        self,
        source: Union[str, Path, gpd.GeoDataFrame],
        district_name: str = "Hamburg_Residential_District",
        border_polygon: Optional[Union[Polygon, List[Tuple[float, float]]]] = None,
        border_crs: str = CRS_WGS84,
        output_path: Optional[Union[str, Path]] = None,
    ) -> DistrictProfileOutput:
        """
        Load and filter the dataset, run all registered modules, and return a validated DistrictProfileOutput.

        Params:
            source: Input file path or GeoDataFrame of ALKIS buildings
            district_name: Non-empty identifier name for the district
            border_polygon: Optional Shapely Polygon or coordinate list for spatial clipping
            border_crs: CRS string of border_polygon (default 'EPSG:4326')
            output_path: Optional file path (.json) or directory path to export the validated JSON profile
        Returns:
            Validated DistrictProfileOutput Pydantic model
        Raises:
            DataLoadError: If reading the source file fails
            DataValidationError: If inputs, filtering, or module outputs fail validation
        """
        # Check input params
        if source is None:
            _log.error("Cannot run pipeline: source is None.")
            raise DataValidationError("source cannot be None.")

        if district_name is None or not isinstance(district_name, str) or len(district_name.strip()) == 0:
            _log.error("Cannot run pipeline: district_name must be a non-empty string.")
            raise DataValidationError("district_name must be a non-empty string.")

        if len(self._modules) == 0:
            _log.error("Cannot run pipeline: no analyzer modules registered.")
            raise DataValidationError("At least one BaseAnalyzerModule must be registered before calling run().")

        # 1. Load and filter building data
        filtered_gdf, border_gdf, initial_count = self._loader.load(
            source=source,
            border_polygon=border_polygon,
            border_crs=border_crs,
        )

        # 2. Execute registered modules and collect validated Pydantic outputs
        module_outputs: Dict[str, ModuleOutputModel] = {}
        for module in self._modules:
            _log.info(f"Running analyzer module: {module.module_name}")
            result_model = module.analyze(gdf=filtered_gdf, border_gdf=border_gdf)
            if not isinstance(result_model, ModuleOutputModel):
                _log.error(f"Module '{module.module_name}' did not return a ModuleOutputModel instance.")
                raise DataValidationError(
                    f"Module '{module.module_name}' must return a ModuleOutputModel instance."
                )
            module_outputs[module.module_name] = result_model

        # 3. Assemble and validate top-level DistrictProfileOutput contract
        active_filter_cfg = self._loader.filter_config
        profile = DistrictProfileOutput(
            district_name=district_name.strip(),
            target_crs=active_filter_cfg.target_crs,
            initial_building_count=initial_count,
            filtered_building_count=len(filtered_gdf),
            filter_config=active_filter_cfg.model_dump(mode="json"),
            modules=module_outputs,
        )

        # 4. Optionally export to JSON file
        if output_path is not None:
            profile.to_json_file(output_path)

        return profile.model_copy(deep=True)
