"""
Reusable ALKIS GeoDataFrame loader, Pydantic filter configuration, custom
exceptions, and TABULA classification helpers extracted for cross-notebook
and preprocessing pipeline interoperability.
"""

import copy
import logging
import math
from pathlib import Path
from typing import Dict, List, Optional, Set, Tuple, Union

import geopandas as gpd
import pandas as pd
from pydantic import BaseModel, ConfigDict, Field, model_validator
from shapely.geometry import Polygon

from src.core.constants import (
    ARCHETYPE_AREA_THRESHOLDS,
    CRS_METRIC,
    CRS_WGS84,
    MINIMUM_GDF_COLUMNS,
    WOHNGEBAEUDE_CODES,
    classify_tabula_archetype,
    map_tabula_epoch,
)

# Configure module-level logger
_log = logging.getLogger(__name__)

# Required keys for TABULA footprint area and adjacency thresholds
REQUIRED_THRESHOLD_KEYS: Tuple[str, ...] = (
    "aux_max_area",
    "sfh_max_area",
    "mfh_max_area",
    "ab_max_area",
    "adjacency_buffer_m",
)

# Required columns for TABULA archetype and epoch annotation
TABULA_REQUIRED_COLUMNS: Set[str] = {
    "gebaeudefunktion",
    "baujahr",
    "grundflaeche",
    "geometry",
}


# --- Custom Exception Hierarchy ---
class ALKISProfilerError(Exception):
    """Base exception for ALKIS District Profiler errors."""


class DataLoadError(ALKISProfilerError, RuntimeError):
    """Raised when an input dataset file cannot be read by GeoPandas."""


class DataValidationError(ALKISProfilerError, ValueError):
    """Raised when input parameters, schema columns, or geometries fail validation."""


# --- Adjustable Data Filter Configuration ---
class DataFilterConfig(BaseModel):
    """Pydantic configuration defining adjustable column and row filtering rules for ALKIS data."""

    model_config = ConfigDict(extra="forbid", validate_assignment=True)

    target_crs: str = Field(
        default=CRS_METRIC,
        description="Target metric CRS code",
    )  # Metric EPSG string
    keep_columns: List[str] = Field(
        default_factory=lambda: sorted(MINIMUM_GDF_COLUMNS),
        description="Required columns to retain after loading",
    )  # Mandatory columns enforced for presence and completeness
    optional_columns: List[str] = Field(
        default_factory=list,
        description="Optional columns to retain if present without enforcing presence or non-null completeness",
    )  # Optional columns preserved when available
    allowed_function_codes: Optional[Set[int]] = Field(
        default_factory=lambda: set(WOHNGEBAEUDE_CODES),
        description="Allowed ALKIS gebaeudefunktion codes (None retains all building types)",
    )  # Set of integer ALKIS codes
    min_valid_year: int = Field(
        default=1500,
        description="Minimum valid construction year (inclusive)",
    )  # Lower bound for baujahr
    max_valid_year: int = Field(
        default=2026,
        description="Maximum valid construction year (inclusive)",
    )  # Upper bound for baujahr
    min_footprint_area_m2: float = Field(
        default=10.0,
        description="Minimum valid building footprint area in m2 (inclusive)",
    )  # Lower bound for grundflaeche in m2
    max_footprint_area_m2: float = Field(
        default=50000.0,
        description="Maximum valid building footprint area in m2 (inclusive)",
    )  # Upper bound for grundflaeche in m2
    drop_incomplete_rows: bool = Field(
        default=True,
        description="Whether to drop rows with NaN/null values in keep_columns",
    )  # Strict completeness flag for keep_columns

    @model_validator(mode="after")
    def _validate_bounds(self) -> "DataFilterConfig":
        """
        Validate CRS string, column lists, year bounds, and footprint area bounds.

        Params:
            None
        Returns:
            Validated DataFilterConfig instance
        Raises:
            ValueError: If any configuration parameter is empty or out of bounds
        """
        if len(self.target_crs.strip()) == 0:
            _log.error("DataFilterConfig validation failed: target_crs cannot be empty.")
            raise ValueError("target_crs must be a non-empty string.")

        if len(self.keep_columns) == 0 or "geometry" not in self.keep_columns:
            _log.error("DataFilterConfig validation failed: keep_columns must include 'geometry'.")
            raise ValueError("keep_columns must be non-empty and contain 'geometry'.")

        for col in self.optional_columns:
            if not isinstance(col, str) or len(col.strip()) == 0:
                _log.error(f"DataFilterConfig validation failed: invalid optional column {col!r}.")
                raise ValueError("All entries in optional_columns must be non-empty strings.")

        if self.min_valid_year <= 0 or self.min_valid_year > self.max_valid_year:
            _log.error("DataFilterConfig validation failed: invalid construction year bounds.")
            raise ValueError("Expected 0 < min_valid_year <= max_valid_year.")

        if self.min_footprint_area_m2 <= 0.0 or self.min_footprint_area_m2 > self.max_footprint_area_m2:
            _log.error("DataFilterConfig validation failed: invalid footprint area bounds.")
            raise ValueError("Expected 0.0 < min_footprint_area_m2 <= max_footprint_area_m2.")

        if self.allowed_function_codes is not None and len(self.allowed_function_codes) == 0:
            _log.error("DataFilterConfig validation failed: allowed_function_codes cannot be an empty set.")
            raise ValueError("allowed_function_codes must be a non-empty set or None.")

        return self


# --- Reusable ALKIS GeoDataFrame Loader ---
class ALKISDataLoader:
    """
    Minimal GeoPandas data loader that validates input schema, standardizes CRS, clips to an
    optional border polygon, and filters columns and rows according to a Pydantic DataFilterConfig.
    """

    def __init__(self, filter_config: Optional[DataFilterConfig] = None) -> None:
        """
        Initialize the ALKIS data loader with an adjustable DataFilterConfig.

        Params:
            filter_config: Optional DataFilterConfig instance (uses default residential config if None)
        Returns:
            None
        Raises:
            DataValidationError: If filter_config is provided but is not a DataFilterConfig instance
        """
        # Check input params
        if filter_config is not None and not isinstance(filter_config, DataFilterConfig):
            _log.error(f"Invalid filter_config type: {type(filter_config)}. Expected DataFilterConfig.")
            raise DataValidationError("filter_config must be a DataFilterConfig instance or None.")

        self._filter_config: DataFilterConfig = (
            filter_config.model_copy(deep=True) if filter_config is not None else DataFilterConfig()
        )  # Active Pydantic filter configuration

    # ------------------ Public Functions ------------------

    @property
    def filter_config(self) -> DataFilterConfig:
        """
        Return a deep copy of the active DataFilterConfig.

        Params:
            None
        Returns:
            DataFilterConfig instance
        Raises:
            None
        """
        return self._filter_config.model_copy(deep=True)

    def load(
        self,
        source: Union[str, Path, gpd.GeoDataFrame],
        border_polygon: Optional[Union[Polygon, List[Tuple[float, float]]]] = None,
        border_crs: str = CRS_WGS84,
        gml_layer: Optional[str] = None,
    ) -> Tuple[gpd.GeoDataFrame, Optional[gpd.GeoDataFrame], int]:
        """
        Load an ALKIS dataset, reproject to target CRS, clip to optional border, and apply DataFilterConfig.

        Params:
            source: File path (.parquet, .geojson, .gpkg, .shp, .gml) or in-memory GeoDataFrame
            border_polygon: Optional Shapely Polygon or coordinate list defining the district boundary
            border_crs: CRS string of border_polygon (default 'EPSG:4326')
            gml_layer: Unsupported GML layer selector; passing a non-None value raises NotImplementedError
        Returns:
            Tuple of (filtered_gdf, border_gdf, initial_row_count)
        Raises:
            NotImplementedError: If source is an .xml file or gml_layer is provided
            DataLoadError: If file does not exist, has an unsupported extension, or fails to read
            DataValidationError: If schema columns, geometries, or filtered results are invalid
        """
        # Check input params
        if source is None or not isinstance(source, (str, Path, gpd.GeoDataFrame)):
            _log.error(f"Invalid source type: {type(source)}. Expected path or GeoDataFrame.")
            raise DataValidationError("source must be a file path (str/Path) or GeoDataFrame.")

        if border_crs is None or not isinstance(border_crs, str) or len(border_crs.strip()) == 0:
            _log.error("Invalid border_crs: must be a non-empty CRS string.")
            raise DataValidationError("border_crs must be a non-empty string.")

        if gml_layer is not None:
            _log.error(f"Unsupported gml_layer argument provided: {gml_layer!r}.")
            raise NotImplementedError("gml_layer selection is not supported in ALKISDataLoader.")

        # 1. Read raw GeoDataFrame and standardize CRS
        raw_gdf = self._read_source(source)
        projected_gdf = self._standardize_crs(raw_gdf)

        # 2. Clip to district border polygon if provided
        border_gdf: Optional[gpd.GeoDataFrame] = None
        if border_polygon is not None:
            border_gdf = self._prepare_border_gdf(border_polygon, border_crs)
            projected_gdf = self._clip_to_border(projected_gdf, border_gdf)

        initial_count = len(projected_gdf)

        # 3. Apply adjustable column pruning and row filtering
        filtered_gdf = self._apply_filter_config(projected_gdf)
        return (
            filtered_gdf.copy(),
            border_gdf.copy() if border_gdf is not None else None,
            initial_count,
        )

    # ------------------ Helper Functions ------------------

    # ------ file reading and CRS helpers ------

    def _read_source(self, source: Union[str, Path, gpd.GeoDataFrame]) -> gpd.GeoDataFrame:
        """
        Read an in-memory GeoDataFrame or GeoPandas-supported file into a GeoDataFrame.

        Params:
            source: File path or GeoDataFrame
        Returns:
            Loaded non-empty GeoDataFrame with a 'geometry' column
        Raises:
            NotImplementedError: If the file extension is .xml
            DataLoadError: If file reading fails or extension is unsupported
            DataValidationError: If loaded dataset is empty or lacks a 'geometry' column
        """
        # Check input params
        if source is None:
            _log.error("Cannot read source: source is None.")
            raise DataValidationError("source cannot be None.")

        if isinstance(source, gpd.GeoDataFrame):
            gdf = source.copy()
        elif isinstance(source, (str, Path)):
            path = Path(source)
            suffix = path.suffix.lower()
            if suffix == ".xml":
                _log.error(f"XML input is not supported: {path}")
                raise NotImplementedError(f"XML input files are not supported in ALKISDataLoader: {path}")

            if not path.exists() or not path.is_file():
                _log.error(f"Input file does not exist: {path}")
                raise DataLoadError(f"Input file does not exist: {path}")

            allowed_suffixes = {".parquet", ".geojson", ".json", ".gpkg", ".shp", ".gml"}
            if suffix not in allowed_suffixes:
                _log.error(f"Unsupported file extension '{suffix}' for '{path}'.")
                raise DataLoadError(
                    f"Unsupported file extension '{suffix}'. Expected one of {allowed_suffixes}."
                )

            try:
                gdf = gpd.read_parquet(path) if suffix == ".parquet" else gpd.read_file(path)
            except Exception as exc:
                _log.error(f"Failed to read file '{path}': {exc}")
                raise DataLoadError(f"Failed to read file '{path}': {exc}") from exc
        else:
            _log.error(f"Unsupported source type: {type(source)}.")
            raise DataValidationError(f"Unsupported source type: {type(source)}.")

        if not isinstance(gdf, gpd.GeoDataFrame) or "geometry" not in gdf.columns:
            _log.error("Loaded dataset does not contain a valid 'geometry' column.")
            raise DataValidationError("Loaded dataset does not contain a valid 'geometry' column.")

        if len(gdf) == 0:
            _log.error("Loaded dataset is empty (0 rows).")
            raise DataValidationError("Loaded dataset is empty (0 rows).")

        return gdf

    def _standardize_crs(self, gdf: gpd.GeoDataFrame) -> gpd.GeoDataFrame:
        """
        Ensure the GeoDataFrame is projected in self._filter_config.target_crs.

        Params:
            gdf: Input GeoDataFrame
        Returns:
            GeoDataFrame projected in target_crs
        Raises:
            DataValidationError: If gdf is None or not a GeoDataFrame
        """
        # Check input params
        if gdf is None or not isinstance(gdf, gpd.GeoDataFrame):
            _log.error("Invalid GeoDataFrame passed to _standardize_crs.")
            raise DataValidationError("gdf must be a GeoDataFrame.")

        target_crs = self._filter_config.target_crs
        result = gdf.copy()
        if result.crs is None:
            _log.warning(f"Input GeoDataFrame has no CRS; setting CRS to {target_crs}.")
            result = result.set_crs(target_crs)
        elif str(result.crs).upper() != target_crs.upper():
            result = result.to_crs(target_crs)

        return result

    def _prepare_border_gdf(
        self,
        border_polygon: Union[Polygon, List[Tuple[float, float]]],
        border_crs: str,
    ) -> gpd.GeoDataFrame:
        """
        Validate and project a border polygon or coordinate sequence into target_crs.

        Params:
            border_polygon: Shapely Polygon or sequence of (x, y) coordinate pairs
            border_crs: Source CRS string of border_polygon
        Returns:
            Single-feature GeoDataFrame in target_crs
        Raises:
            DataValidationError: If border polygon is malformed, empty, or has zero area
        """
        # Check input params
        if border_polygon is None or not isinstance(border_polygon, (Polygon, list, tuple)):
            _log.error(f"Unsupported border_polygon type: {type(border_polygon)}.")
            raise DataValidationError("border_polygon must be a Polygon or coordinate sequence.")

        try:
            poly = (
                Polygon(border_polygon)
                if isinstance(border_polygon, (list, tuple))
                else border_polygon
            )
            if not poly.is_valid or poly.is_empty:
                poly = poly.buffer(0)
            if poly.is_empty or poly.area <= 0.0:
                raise DataValidationError("Border polygon has zero area or is invalid.")

            return gpd.GeoDataFrame(geometry=[poly], crs=border_crs).to_crs(
                self._filter_config.target_crs
            )
        except DataValidationError:
            raise
        except Exception as exc:
            _log.error(f"Invalid border polygon coordinates: {exc}")
            raise DataValidationError(f"Invalid border polygon coordinates: {exc}") from exc

    def _clip_to_border(
        self,
        gdf: gpd.GeoDataFrame,
        border_gdf: gpd.GeoDataFrame,
    ) -> gpd.GeoDataFrame:
        """
        Subset buildings to those intersecting the projected district border polygon.

        Params:
            gdf: Building GeoDataFrame in target_crs
            border_gdf: Single-row border GeoDataFrame in target_crs
        Returns:
            Clipped GeoDataFrame of intersecting buildings
        Raises:
            DataValidationError: If inputs are invalid or 0 buildings intersect the border
        """
        # Check input params
        if gdf is None or not isinstance(gdf, gpd.GeoDataFrame) or len(gdf) == 0:
            raise DataValidationError("gdf must be a non-empty GeoDataFrame.")

        if border_gdf is None or not isinstance(border_gdf, gpd.GeoDataFrame) or len(border_gdf) == 0:
            raise DataValidationError("border_gdf must be a non-empty GeoDataFrame.")

        clipped = gdf[gdf.geometry.intersects(border_gdf.geometry.iloc[0])].copy()
        if len(clipped) == 0:
            _log.error("No buildings intersect with the provided border polygon.")
            raise DataValidationError("No buildings intersect with the provided border polygon.")

        return clipped

    # ------ configurable column and row filtering helpers ------

    def _apply_filter_config(self, gdf: gpd.GeoDataFrame) -> gpd.GeoDataFrame:
        """
        Execute column pruning, geometry cleaning, completeness filtering, and bounds filtering.

        Params:
            gdf: Projected GeoDataFrame of buildings
        Returns:
            Cleaned and filtered GeoDataFrame
        Raises:
            DataValidationError: If required columns are missing or all rows are filtered out
        """
        # Check input params
        if gdf is None or not isinstance(gdf, gpd.GeoDataFrame) or len(gdf) == 0:
            raise DataValidationError("gdf must be a non-empty GeoDataFrame.")

        # 1. Keep only configured required and available optional columns
        df = self._subset_and_validate_columns(gdf)

        # 2. Repair and filter polygonal geometries
        df = self._clean_geometries(df)

        # 3. Coerce numeric attributes, drop incomplete rows, and apply value bounds
        df = self._filter_attributes_and_completeness(df)

        _log.info(
            f"Filtering completed: retained {len(df)} / {len(gdf)} valid building(s) "
            f"with columns {list(df.columns)}."
        )
        return df

    def _subset_and_validate_columns(self, gdf: gpd.GeoDataFrame) -> gpd.GeoDataFrame:
        """
        Verify all keep_columns exist in gdf and retain keep_columns plus any present optional_columns.

        Params:
            gdf: Input GeoDataFrame
        Returns:
            GeoDataFrame restricted to keep_columns and available optional_columns
        Raises:
            DataValidationError: If any column in keep_columns is missing from gdf
        """
        # Check input params
        if gdf is None or not isinstance(gdf, gpd.GeoDataFrame):
            raise DataValidationError("gdf must be a GeoDataFrame.")

        keep_cols = list(self._filter_config.keep_columns)
        missing = [col for col in keep_cols if col not in gdf.columns]
        if len(missing) > 0:
            _log.error(f"Input data is missing required column(s): {missing}")
            raise DataValidationError(f"Missing required column(s): {missing}")

        # Preserve configured optional columns if present without requiring them
        selected_cols = list(keep_cols)
        for opt_col in self._filter_config.optional_columns:
            if opt_col in gdf.columns and opt_col not in selected_cols:
                selected_cols.append(opt_col)

        return gpd.GeoDataFrame(gdf[selected_cols].copy(), geometry="geometry", crs=gdf.crs)

    def _clean_geometries(self, gdf: gpd.GeoDataFrame) -> gpd.GeoDataFrame:
        """
        Remove null/empty geometries, repair invalid rings via buffer(0), and keep only polygons.

        Params:
            gdf: GeoDataFrame to clean
        Returns:
            GeoDataFrame with valid Polygon/MultiPolygon geometries
        Raises:
            DataValidationError: If gdf is invalid or all geometries are dropped
        """
        # Check input params
        if gdf is None or not isinstance(gdf, gpd.GeoDataFrame) or len(gdf) == 0:
            raise DataValidationError("gdf must be a non-empty GeoDataFrame.")

        df = gdf[~(gdf.geometry.isna() | gdf.geometry.is_empty)].copy()
        if len(df) > 0:
            invalid_mask = ~df.geometry.is_valid
            if invalid_mask.any():
                df.loc[invalid_mask, "geometry"] = df.loc[invalid_mask, "geometry"].buffer(0)

            poly_mask = df.geometry.geom_type.isin(["Polygon", "MultiPolygon"]) & (
                df.geometry.area >= self._filter_config.min_footprint_area_m2
            )
            df = df[poly_mask].copy()

        if len(df) == 0:
            _log.error("All buildings were dropped during geometry validation.")
            raise DataValidationError("No valid polygonal building geometries found.")

        return df.reset_index(drop=True)

    def _filter_attributes_and_completeness(self, gdf: gpd.GeoDataFrame) -> gpd.GeoDataFrame:
        """
        Coerce numeric columns, drop rows with missing keep_columns values, and filter by function code, year, and area.

        Params:
            gdf: GeoDataFrame with valid geometries
        Returns:
            Filtered GeoDataFrame satisfying all DataFilterConfig constraints
        Raises:
            DataValidationError: If 0 buildings remain after filtering
        """
        # Check input params
        if gdf is None or not isinstance(gdf, gpd.GeoDataFrame) or len(gdf) == 0:
            raise DataValidationError("gdf must be a non-empty GeoDataFrame.")

        df = gdf.copy()
        cfg = self._filter_config

        # Coerce core numeric columns when present
        if "gebaeudefunktion" in df.columns:
            df["gebaeudefunktion"] = pd.to_numeric(df["gebaeudefunktion"], errors="coerce").astype("Int64")
        if "baujahr" in df.columns:
            df["baujahr"] = pd.to_numeric(df["baujahr"], errors="coerce").round().astype("Int64")
        if "grundflaeche" in df.columns:
            df["grundflaeche"] = pd.to_numeric(df["grundflaeche"], errors="coerce")

        # Drop incomplete rows across required keep_columns only (optional_columns may contain nulls)
        if cfg.drop_incomplete_rows:
            non_geom_cols = [c for c in cfg.keep_columns if c != "geometry"]
            if len(non_geom_cols) > 0:
                df = df.dropna(subset=non_geom_cols).copy()

        # Filter by allowed ALKIS building function codes (e.g., residential only)
        if cfg.allowed_function_codes is not None and "gebaeudefunktion" in df.columns:
            allowed_list = list(cfg.allowed_function_codes)
            df = df[df["gebaeudefunktion"].isin(allowed_list)].copy()

        # Filter by valid construction year bounds
        if "baujahr" in df.columns:
            year_mask = df["baujahr"].isna() | (
                (df["baujahr"] >= cfg.min_valid_year) & (df["baujahr"] <= cfg.max_valid_year)
            )
            df = df[year_mask].copy()

        # Filter by valid footprint area bounds
        if "grundflaeche" in df.columns:
            area_mask = df["grundflaeche"].isna() | (
                (df["grundflaeche"] >= cfg.min_footprint_area_m2)
                & (df["grundflaeche"] <= cfg.max_footprint_area_m2)
            )
            df = df[area_mask].copy()

        if len(df) == 0:
            _log.error("All buildings were filtered out by DataFilterConfig constraints.")
            raise DataValidationError("No buildings matched the configured DataFilterConfig criteria.")

        return df.reset_index(drop=True)


# ------------------ Public Functions ------------------

def resolve_area_thresholds(
    area_thresholds: Optional[Dict[str, float]] = None,
) -> Dict[str, float]:
    """
    Merge optional custom footprint/adjacency thresholds onto ARCHETYPE_AREA_THRESHOLDS and validate values.

    Params:
        area_thresholds: Optional dictionary overriding keys in ARCHETYPE_AREA_THRESHOLDS
    Returns:
        Validated deep-copied dictionary of positive float thresholds
    Raises:
        DataValidationError: If area_thresholds is invalid or any required key is missing or non-positive
    """
    # Check input params
    active = copy.deepcopy(ARCHETYPE_AREA_THRESHOLDS)
    if area_thresholds is not None:
        if not isinstance(area_thresholds, dict):
            _log.error("Invalid area_thresholds: expected a dictionary or None.")
            raise DataValidationError("area_thresholds must be a dictionary or None.")
        active.update(area_thresholds)

    for key in REQUIRED_THRESHOLD_KEYS:
        if key not in active:
            _log.error(f"Missing required threshold '{key}'.")
            raise DataValidationError(f"Threshold '{key}' must be a positive number.")
        try:
            numeric_val = float(active[key])
        except (TypeError, ValueError) as exc:
            _log.error(f"Non-numeric threshold '{key}': {active[key]}")
            raise DataValidationError(f"Threshold '{key}' must be a positive number.") from exc

        if not math.isfinite(numeric_val) or numeric_val <= 0.0:
            _log.error(f"Invalid or non-positive threshold '{key}': {numeric_val}")
            raise DataValidationError(f"Threshold '{key}' must be a positive number.")
        active[key] = numeric_val

    return active


def compute_touching_neighbors(
    gdf: gpd.GeoDataFrame,
    adjacency_buffer_m: float = ARCHETYPE_AREA_THRESHOLDS["adjacency_buffer_m"],
) -> pd.Series:
    """
    Count adjacent building polygons within adjacency_buffer_m for each building in a metric GeoDataFrame.

    Params:
        gdf: Non-empty GeoDataFrame with valid metric polygon geometries
        adjacency_buffer_m: Positive buffer distance in meters for shared-wall detection
    Returns:
        Integer Series of touching neighbor counts aligned to gdf.index
    Raises:
        DataValidationError: If gdf is invalid/empty or adjacency_buffer_m is not a positive finite number
    """
    # Check input params
    if gdf is None or not isinstance(gdf, gpd.GeoDataFrame) or len(gdf) == 0:
        _log.error("Cannot compute touching neighbors: gdf must be a non-empty GeoDataFrame.")
        raise DataValidationError("gdf must be a non-empty GeoDataFrame.")

    if "geometry" not in gdf.columns:
        _log.error("Cannot compute touching neighbors: gdf is missing 'geometry' column.")
        raise DataValidationError("gdf must contain a 'geometry' column.")

    try:
        buffer_val = float(adjacency_buffer_m)
    except (TypeError, ValueError) as exc:
        _log.error(f"Invalid adjacency_buffer_m: {adjacency_buffer_m}")
        raise DataValidationError("adjacency_buffer_m must be a positive finite number.") from exc

    if not math.isfinite(buffer_val) or buffer_val <= 0.0:
        _log.error(f"Non-positive adjacency_buffer_m: {buffer_val}")
        raise DataValidationError("adjacency_buffer_m must be a positive finite number.")

    # Query spatial index against buffered footprints
    buffered = gdf.geometry.buffer(buffer_val)
    sindex = gdf.sindex
    counts: List[int] = []

    for idx, geom in enumerate(buffered):
        candidate_indices = list(sindex.intersection(geom.bounds))
        touch_cnt = sum(
            1
            for m_idx in candidate_indices
            if m_idx != idx and geom.intersects(gdf.geometry.iloc[m_idx])
        )
        counts.append(touch_cnt)

    return pd.Series(counts, index=gdf.index, dtype=int)


def annotate_tabula_columns(
    gdf: gpd.GeoDataFrame,
    thresholds: Optional[Dict[str, float]] = None,
    strict: bool = False,
) -> gpd.GeoDataFrame:
    """
    Annotate a copy of an ALKIS GeoDataFrame with touching_neighbors, tabula_archetype, and tabula_epoch.

    Params:
        gdf: Non-empty GeoDataFrame containing gebaeudefunktion, baujahr, grundflaeche, and geometry
        thresholds: Optional dictionary overriding ARCHETYPE_AREA_THRESHOLDS
        strict: If True, raise DataValidationError on row classification errors instead of assigning 'OTHER'
    Returns:
        Annotated copy of the input GeoDataFrame
    Raises:
        DataValidationError: If gdf is invalid, empty, missing required columns, or strict classification fails
    """
    # Check input params
    if gdf is None or not isinstance(gdf, gpd.GeoDataFrame) or len(gdf) == 0:
        _log.error("Cannot annotate TABULA columns: gdf must be a non-empty GeoDataFrame.")
        raise DataValidationError("gdf must be a non-empty GeoDataFrame.")

    missing = [col for col in TABULA_REQUIRED_COLUMNS if col not in gdf.columns]
    if len(missing) > 0:
        _log.error(f"Cannot annotate TABULA columns: missing required column(s) {missing}.")
        raise DataValidationError(f"Missing required columns: {missing}")

    active_thresholds = resolve_area_thresholds(thresholds)
    df = gdf.copy()

    # Compute touching neighbors and classify TABULA archetype per row
    df["touching_neighbors"] = compute_touching_neighbors(
        df,
        adjacency_buffer_m=active_thresholds["adjacency_buffer_m"],
    )

    archetypes: List[str] = []
    for row_idx, row in df.iterrows():
        try:
            archetype = classify_tabula_archetype(
                code=row["gebaeudefunktion"],
                area_m2=row["grundflaeche"],
                touching_neighbors=int(row["touching_neighbors"]),
                thresholds=active_thresholds,
            )
        except ValueError as exc:
            if strict:
                _log.error(f"Row {row_idx} failed strict TABULA classification: {exc}")
                raise DataValidationError(
                    f"Row {row_idx} failed TABULA classification: {exc}"
                ) from exc
            _log.warning(f"Row {row_idx} failed TABULA classification ({exc}); assigning 'OTHER'.")
            archetype = "OTHER"
        archetypes.append(archetype)

    df["tabula_archetype"] = archetypes
    df["tabula_epoch"] = df["baujahr"].apply(map_tabula_epoch)
    return df
