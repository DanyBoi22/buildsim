"""
Efficient GIS dataset inspector, column profiler, server-side attribute filter
engine, and extensible spatial preview interface for large ALKIS datasets.

Design Goals:
    - Metadata-first inspection: reads GeoParquet footers via PyArrow and vector
      headers via pyogrio/Fiona without loading geometries into memory.
    - Broad format support across data/: Parquet/GeoParquet (.parquet, .pq,
      .geoparquet), vector GIS (.gpkg, .shp, .geojson, .gml, .fgb, .kml),
      ALKIS/CityGML/generic XML (.xml), and CSV (.csv).
    - Bounded memory pagination: seeks directly to target Parquet row groups or
      streams attribute/XML batches while omitting geometry payloads.
    - Reusable Tier 2 attribute filtering shared between the interactive viewer
      and the GIS filter/export pipeline.
    - Clean Tier 3 spatial extensibility: extracts native and WGS84 bounding
      boxes today and exposes BaseSpatialPreviewProvider for pluggable map
      renderers (Matplotlib PNG or viewport GeoJSON) later.
"""

from __future__ import annotations

import csv
import itertools
import json
import logging
import math
import re
import xml.etree.ElementTree as ET
from abc import ABC, abstractmethod
from collections import Counter
from pathlib import Path
from typing import Any, Dict, List, Literal, Optional, Sequence, Set, Tuple, Union

import geopandas as gpd
import numpy as np
import pandas as pd
from pydantic import BaseModel, ConfigDict, Field, model_validator

from src.core.constants import CRS_WGS84
from src.core.gis_loader import DataLoadError, DataValidationError

# Configure module-level logger
_log = logging.getLogger(__name__)

# Supported inspectable file extensions and default batch/profiling limits
PARQUET_EXTENSIONS: Set[str] = {".parquet", ".pq", ".geoparquet"}
INSPECTABLE_EXTENSIONS: Set[str] = PARQUET_EXTENSIONS | {
    ".geojson",
    ".json",
    ".gpkg",
    ".shp",
    ".gml",
    ".fgb",
    ".kml",
    ".xml",
    ".csv",
}
DEFAULT_PAGE_SIZE: int = 50
MAX_PAGE_SIZE: int = 500
DEFAULT_PROFILE_SAMPLE_ROWS: int = 25000
MAX_PROFILE_SAMPLE_ROWS: int = 200000
DEFAULT_STREAM_BATCH_SIZE: int = 16384
MAX_SAMPLE_VALUES: int = 5

# Known geospatial / tabular record tag names for streaming XML inspection
_KNOWN_XML_RECORD_TAGS: Tuple[str, ...] = (
    "AX_Gebaeude",
    "Building",
    "BuildingPart",
    "Gebaeude",
    "featureMember",
    "member",
    "Feature",
    "record",
    "row",
    "item",
    "entry",
)
_XML_GEOMETRY_LOCAL_TAGS: Set[str] = {
    "geometry",
    "position",
    "poslist",
    "pos",
    "polygon",
    "multipolygon",
    "surface",
    "multisurface",
    "solid",
    "multisolid",
    "linearring",
    "exterior",
    "interior",
    "coordinates",
    "lod0footprint",
    "lod1solid",
    "lod2solid",
    "boundedby",
}

FilterOperator = Literal[
    "eq",
    "neq",
    "gt",
    "gte",
    "lt",
    "lte",
    "contains",
    "in",
    "not_null",
    "is_null",
]


# ==============================================================================
# 1. PYDANTIC DATA CONTRACTS
# ==============================================================================

class AttributeFilterCondition(BaseModel):
    """Single server-side attribute filter predicate applied to a tabular column."""

    model_config = ConfigDict(extra="forbid", validate_assignment=True)

    column: str = Field(..., min_length=1, description="Target attribute column name")
    operator: FilterOperator = Field(..., description="Comparison operator identifier")
    value: Optional[Any] = Field(
        default=None,
        description="Comparison operand (ignored for 'is_null' and 'not_null')",
    )  # Filter target value

    @model_validator(mode="after")
    def _validate_condition(self) -> "AttributeFilterCondition":
        """
        Validate that column is non-empty and required operators include a non-null operand.

        Params:
            None
        Returns:
            Validated AttributeFilterCondition instance
        Raises:
            ValueError: If column is blank or operand is missing for value-requiring operators
        """
        clean_col = self.column.strip()
        if len(clean_col) == 0:
            _log.error("AttributeFilterCondition rejected blank column name.")
            raise ValueError("column must be a non-empty string.")
        object.__setattr__(self, "column", clean_col)

        if self.operator not in {"is_null", "not_null"}:
            if self.value is None or (isinstance(self.value, str) and len(self.value.strip()) == 0):
                _log.error(f"AttributeFilterCondition '{clean_col} {self.operator}' missing value.")
                raise ValueError(f"Operator '{self.operator}' requires a non-empty value.")

        return self


class ColumnProfileModel(BaseModel):
    """Schema and Tier 2 statistical summary for a single dataset column."""

    model_config = ConfigDict(extra="forbid")

    name: str = Field(..., min_length=1, description="Column name")
    dtype: str = Field(..., min_length=1, description="Detected Arrow/Pandas/OGR/XML data type")
    is_geometry: bool = Field(default=False, description="True if column holds spatial geometry")
    null_count: Optional[int] = Field(default=None, ge=0, description="Observed null count")
    null_rate_pct: Optional[float] = Field(default=None, ge=0.0, le=100.0, description="Null percentage [%]")
    non_null_count: Optional[int] = Field(default=None, ge=0, description="Observed non-null count")
    unique_count: Optional[int] = Field(default=None, ge=0, description="Distinct non-null values in profile scope")
    min_val: Optional[Any] = Field(default=None, description="Minimum numeric/ordered value if available")
    max_val: Optional[Any] = Field(default=None, description="Maximum numeric/ordered value if available")
    sample_values: List[Any] = Field(
        default_factory=list,
        description="Representative distinct sample values from the column",
    )  # Preview values


class SpatialExtentModel(BaseModel):
    """Bounding box and CRS metadata enabling future Tier 3 spatial map viewports."""

    model_config = ConfigDict(extra="forbid")

    crs: Optional[str] = Field(default=None, description="Detected native CRS string")
    bbox_native: Optional[List[float]] = Field(
        default=None,
        description="Native CRS bounding box [minx, miny, maxx, maxy]",
    )  # Native bounds
    bbox_wgs84: Optional[List[float]] = Field(
        default=None,
        description="Reprojected EPSG:4326 bounding box [min_lon, min_lat, max_lon, max_lat]",
    )  # WGS84 bounds for web maps
    center_wgs84: Optional[List[float]] = Field(
        default=None,
        description="WGS84 center coordinate [lon, lat]",
    )  # Initial map center
    supports_map_preview: bool = Field(
        default=False,
        description="True when geometry and valid spatial bounds are available",
    )  # Tier 3 readiness flag


class SpatialPreviewRequest(BaseModel):
    """Extensible request contract for future Tier 3 spatial map preview providers."""

    model_config = ConfigDict(extra="forbid", validate_assignment=True)

    source_path: str = Field(..., min_length=1, description="Relative path to GIS file under data/")
    bbox: Optional[List[float]] = Field(
        default=None,
        description="Optional viewport bounding box [minx, miny, maxx, maxy]",
    )  # Viewport filter
    bbox_crs: str = Field(default=CRS_WGS84, min_length=1, description="CRS of bbox coordinates")
    max_features: int = Field(default=2000, ge=1, le=50000, description="Maximum features to render")
    simplify_tolerance_m: Optional[float] = Field(
        default=None,
        ge=0.0,
        description="Optional geometry simplification tolerance in meters",
    )  # Simplification tolerance
    color_by: Optional[str] = Field(default=None, description="Optional attribute column for choropleth styling")
    filters: Optional[List[AttributeFilterCondition]] = Field(
        default=None,
        description="Optional attribute filter conditions matching the tabular inspector",
    )  # Shared Tier 2 filters
    provider: str = Field(default="default", min_length=1, description="Registered spatial provider key")

    @model_validator(mode="after")
    def _validate_bbox(self) -> "SpatialPreviewRequest":
        """
        Validate optional viewport bounding box structure and coordinate ordering.

        Params:
            None
        Returns:
            Validated SpatialPreviewRequest instance
        Raises:
            ValueError: If bbox does not contain exactly 4 finite numbers with min <= max
        """
        if self.bbox is not None:
            if len(self.bbox) != 4 or not all(math.isfinite(float(v)) for v in self.bbox):
                raise ValueError("bbox must contain exactly 4 finite numbers [minx, miny, maxx, maxy].")
            if self.bbox[0] > self.bbox[2] or self.bbox[1] > self.bbox[3]:
                raise ValueError("bbox coordinates must satisfy minx <= maxx and miny <= maxy.")
        return self


class GisInspectResponse(BaseModel):
    """Validated response contract returned by GisDatasetInspector.inspect_dataset."""

    model_config = ConfigDict(extra="forbid")

    file_name: str = Field(..., min_length=1, description="Inspected filename")
    file_format: str = Field(..., min_length=1, description="Detected format ('parquet', 'gpkg', 'xml', etc.)")
    engine: str = Field(..., min_length=1, description="Backend reader engine used")
    crs: Optional[str] = Field(default=None, description="Detected CRS string")
    geometry_column: Optional[str] = Field(default=None, description="Name of geometry column if present")
    geometry_type: Optional[str] = Field(default=None, description="Detected geometry type if available")
    has_geometry: bool = Field(default=False, description="True if dataset contains a spatial geometry column")
    total_rows: Optional[int] = Field(default=None, ge=0, description="Total rows/features in file")
    filtered_rows: int = Field(..., ge=0, description="Row count after applying active attribute filters")
    page: int = Field(..., ge=1, description="Current 1-based page index")
    page_size: int = Field(..., ge=1, description="Maximum rows returned per page")
    total_pages: int = Field(..., ge=1, description="Total available pages for filtered result")
    profile_sampled: bool = Field(default=False, description="True if column profiling used a bounded row sample")
    profile_sample_size: int = Field(default=0, ge=0, description="Rows inspected to compute column profiles")
    spatial_extent: SpatialExtentModel = Field(
        default_factory=SpatialExtentModel,
        description="Spatial bounds and WGS84 center metadata for Tier 3 map integration",
    )  # Spatial extent metadata
    available_spatial_providers: List[str] = Field(
        default_factory=list,
        description="Names of registered Tier 3 spatial preview providers",
    )  # Registered Tier 3 plugins
    columns: List[ColumnProfileModel] = Field(
        default_factory=list,
        description="Schema and profile metadata for all columns",
    )  # Column profiles
    selected_columns: List[str] = Field(
        default_factory=list,
        description="Ordered non-geometry columns included in rows",
    )  # Active display columns
    rows: List[Dict[str, Any]] = Field(
        default_factory=list,
        description="Paginated JSON-safe tabular records",
    )  # Page rows


# Resolve forward references across Pydantic v2 versions with postponed annotations
AttributeFilterCondition.model_rebuild()
ColumnProfileModel.model_rebuild()
SpatialExtentModel.model_rebuild()
SpatialPreviewRequest.model_rebuild()
GisInspectResponse.model_rebuild()


# ==============================================================================
# 2. EXTENSIBLE TIER 3 SPATIAL PREVIEW INTERFACE
# ==============================================================================

class BaseSpatialPreviewProvider(ABC):
    """Abstract plugin interface for future Tier 3 spatial map renderers (PNG or viewport GeoJSON)."""

    # ------------------ Public Functions ------------------

    @property
    @abstractmethod
    def provider_name(self) -> str:
        """
        Return the unique identifier key for this spatial preview provider.

        Params:
            None
        Returns:
            Unique non-empty provider name string
        Raises:
            NotImplementedError: If not implemented by concrete subclass
        """

    @abstractmethod
    def render_preview(
        self,
        source_path: Path,
        request: SpatialPreviewRequest,
    ) -> Dict[str, Any]:
        """
        Produce a spatial map preview payload (e.g., GeoJSON FeatureCollection or base64/URL PNG).

        Params:
            source_path: Resolved Path to the GIS file on disk
            request: Validated SpatialPreviewRequest specifying viewport, cap, and filters
        Returns:
            JSON-serializable preview payload dictionary
        Raises:
            NotImplementedError: If not implemented by concrete subclass
        """


# ==============================================================================
# 3. REUSABLE SERVER-SIDE ATTRIBUTE FILTERING
# ==============================================================================

# ------------------ Public Functions ------------------

def apply_attribute_filters(
    df: pd.DataFrame,
    filters: Optional[Sequence[AttributeFilterCondition]],
) -> pd.DataFrame:
    """
    Apply a sequence of AttributeFilterCondition predicates to a DataFrame or GeoDataFrame.

    Params:
        df: Input DataFrame or GeoDataFrame
        filters: Optional sequence of validated AttributeFilterCondition instances
    Returns:
        Filtered copy of df (preserving GeoDataFrame type and CRS when applicable)
    Raises:
        DataValidationError: If df is invalid, a filter column is missing, or a numeric operand is invalid
    """
    if df is None or not isinstance(df, pd.DataFrame):
        _log.error("Cannot apply attribute filters: df must be a pandas DataFrame.")
        raise DataValidationError("df must be a pandas DataFrame or GeoDataFrame.")

    if filters is None or len(filters) == 0 or len(df) == 0:
        return df.copy()

    mask = pd.Series(True, index=df.index, dtype=bool)
    for cond in filters:
        if not isinstance(cond, AttributeFilterCondition):
            cond = AttributeFilterCondition.model_validate(cond)
        if cond.column not in df.columns:
            _log.error(f"Attribute filter references missing column '{cond.column}'.")
            raise DataValidationError(f"Filter column '{cond.column}' does not exist in dataset.")
        mask = mask & _build_filter_mask(df[cond.column], cond)

    return df.loc[mask].copy()


# ------------------ Helper Functions ------------------

def _build_filter_mask(
    series: pd.Series,
    cond: AttributeFilterCondition,
) -> pd.Series:
    """
    Evaluate one AttributeFilterCondition against a single pandas Series with safe NA handling.

    Params:
        series: Target pandas Series
        cond: Validated AttributeFilterCondition
    Returns:
        Boolean pandas Series aligned to series.index with no NA values
    Raises:
        DataValidationError: If an ordering operator receives a non-numeric value
    """
    op = cond.operator
    if op == "is_null":
        return series.isna().astype(bool)
    if op == "not_null":
        return series.notna().astype(bool)

    if op == "contains":
        needle = str(cond.value).strip()
        matched = series.notna() & series.astype(str).str.contains(
            needle, case=False, na=False, regex=False
        )
        return matched.astype(bool)

    if op in {"gt", "gte", "lt", "lte"}:
        num_val = _coerce_filter_float(cond.value, cond.column, op)
        num_series = pd.to_numeric(series, errors="coerce")
        if op == "gt":
            return (num_series > num_val).fillna(False).astype(bool)
        if op == "gte":
            return (num_series >= num_val).fillna(False).astype(bool)
        if op == "lt":
            return (num_series < num_val).fillna(False).astype(bool)
        return (num_series <= num_val).fillna(False).astype(bool)

    if op == "in":
        items = _parse_in_values(cond.value)
        if pd.api.types.is_numeric_dtype(series):
            num_items = []
            for item in items:
                try:
                    num_items.append(float(item))
                except (TypeError, ValueError):
                    pass
            if len(num_items) > 0:
                return pd.to_numeric(series, errors="coerce").isin(num_items).fillna(False).astype(bool)
        str_items = [str(item).strip() for item in items]
        return (series.notna() & series.astype(str).str.strip().isin(str_items)).astype(bool)

    is_eq = op == "eq"
    if pd.api.types.is_bool_dtype(series):
        bool_val = _coerce_filter_bool(cond.value, cond.column)
        matched = (series == bool_val).fillna(False).astype(bool)
        return matched if is_eq else (series.notna() & ~matched).astype(bool)

    if pd.api.types.is_numeric_dtype(series):
        try:
            num_val = float(cond.value)
            if math.isfinite(num_val):
                num_series = pd.to_numeric(series, errors="coerce")
                matched = (num_series == num_val).fillna(False).astype(bool)
                return matched if is_eq else (num_series.notna() & ~matched).astype(bool)
        except (TypeError, ValueError):
            pass

    target_str = str(cond.value).strip()
    str_series = series.astype(str).str.strip()
    matched = (series.notna() & (str_series == target_str)).astype(bool)
    return matched if is_eq else (series.notna() & ~matched).astype(bool)


def _coerce_filter_float(raw_value: Any, column: str, operator: str) -> float:
    """
    Parse a finite numeric float operand for range comparison filter operators.

    Params:
        raw_value: Raw operand from AttributeFilterCondition
        column: Column name for error reporting
        operator: Operator name for error reporting
    Returns:
        Finite float value
    Raises:
        DataValidationError: If raw_value is not a finite number
    """
    try:
        parsed = float(raw_value)
    except (TypeError, ValueError) as exc:
        raise DataValidationError(
            f"Filter '{column} {operator}' requires a numeric value, got {raw_value!r}."
        ) from exc

    if not math.isfinite(parsed):
        raise DataValidationError(f"Filter '{column} {operator}' requires a finite numeric value.")
    return parsed


def _coerce_filter_bool(raw_value: Any, column: str) -> bool:
    """
    Parse a boolean operand from a bool, int, or standard true/false string.

    Params:
        raw_value: Raw operand from AttributeFilterCondition
        column: Column name for error reporting
    Returns:
        Boolean value
    Raises:
        DataValidationError: If raw_value cannot be interpreted as a boolean
    """
    if isinstance(raw_value, bool):
        return raw_value
    clean = str(raw_value).strip().lower()
    if clean in {"true", "1", "yes", "t"}:
        return True
    if clean in {"false", "0", "no", "f"}:
        return False
    raise DataValidationError(f"Boolean column '{column}' requires true/false value, got {raw_value!r}.")


def _parse_in_values(raw_value: Any) -> List[Any]:
    """
    Normalize an 'in' filter operand from a list/tuple or comma-separated string.

    Params:
        raw_value: List, tuple, or comma-separated string of candidate values
    Returns:
        Non-empty list of values
    Raises:
        DataValidationError: If no non-empty values remain
    """
    if isinstance(raw_value, (list, tuple, set)):
        items = [v for v in raw_value if v is not None and str(v).strip() != ""]
    else:
        items = [part.strip() for part in str(raw_value).split(",") if len(part.strip()) > 0]

    if len(items) == 0:
        raise DataValidationError("Operator 'in' requires at least one non-empty value.")
    return items


# ==============================================================================
# 4. MODULAR GIS DATASET INSPECTOR
# ==============================================================================

class GisDatasetInspector:
    """
    Metadata-first GIS dataset inspector supporting GeoParquet, GeoPackage,
    Shapefile, GeoJSON, GML, FlatGeobuf, KML, XML, and CSV files with
    bounded-memory pagination, Tier 2 column profiling, server-side attribute
    filtering, and pluggable Tier 3 spatial preview providers.
    """

    def __init__(
        self,
        profile_sample_rows: int = DEFAULT_PROFILE_SAMPLE_ROWS,
        stream_batch_size: int = DEFAULT_STREAM_BATCH_SIZE,
    ) -> None:
        """
        Initialize the inspector with bounded profiling and streaming batch sizes.

        Params:
            profile_sample_rows: Maximum non-geometry rows sampled for unique/sample column stats
            stream_batch_size: Row batch size used when streaming filtered datasets
        Returns:
            None
        Raises:
            DataValidationError: If sample or batch sizes are not positive integers
        """
        if (
            isinstance(profile_sample_rows, bool)
            or not isinstance(profile_sample_rows, int)
            or not (1 <= profile_sample_rows <= MAX_PROFILE_SAMPLE_ROWS)
        ):
            raise DataValidationError(
                f"profile_sample_rows must be an integer between 1 and {MAX_PROFILE_SAMPLE_ROWS}."
            )

        if (
            isinstance(stream_batch_size, bool)
            or not isinstance(stream_batch_size, int)
            or stream_batch_size <= 0
        ):
            raise DataValidationError("stream_batch_size must be a positive integer.")

        self._profile_sample_rows: int = profile_sample_rows                 # Max rows for column stats
        self._stream_batch_size: int = stream_batch_size                     # Batch size for filtered scans
        self._spatial_providers: Dict[str, BaseSpatialPreviewProvider] = {}  # Tier 3 plugin registry

    # ------------------ Public Functions ------------------

    def register_spatial_provider(self, provider: BaseSpatialPreviewProvider) -> None:
        """
        Register a Tier 3 spatial preview plugin for future map rendering support.

        Params:
            provider: Concrete BaseSpatialPreviewProvider instance
        Returns:
            None
        Raises:
            TypeError: If provider is not a BaseSpatialPreviewProvider instance
            DataValidationError: If provider_name is empty
        """
        if not isinstance(provider, BaseSpatialPreviewProvider):
            raise TypeError("provider must be a BaseSpatialPreviewProvider instance.")

        name = provider.provider_name.strip()
        if len(name) == 0:
            raise DataValidationError("provider_name must be a non-empty string.")

        self._spatial_providers[name] = provider
        _log.info(f"Registered spatial preview provider '{name}'.")

    def list_spatial_providers(self) -> List[str]:
        """
        Return sorted names of all registered Tier 3 spatial preview providers.

        Params:
            None
        Returns:
            Sorted list of provider name strings
        Raises:
            None
        """
        return sorted(self._spatial_providers.keys())

    def render_spatial_preview(
        self,
        source_path: Union[str, Path],
        request: SpatialPreviewRequest,
    ) -> Dict[str, Any]:
        """
        Delegate a Tier 3 spatial preview request to a registered BaseSpatialPreviewProvider.

        Params:
            source_path: Resolved path to GIS file on disk
            request: Validated SpatialPreviewRequest instance
        Returns:
            JSON-serializable spatial preview payload from the selected provider
        Raises:
            FileNotFoundError: If source_path does not exist
            NotImplementedError: If no spatial preview provider is registered
            DataValidationError: If request or provider key is invalid
        """
        path = self._validate_source_path(source_path)
        if not isinstance(request, SpatialPreviewRequest):
            raise DataValidationError("request must be a SpatialPreviewRequest instance.")

        if len(self._spatial_providers) == 0:
            raise NotImplementedError(
                "Spatial map preview (Tier 3) is not enabled yet. Register a "
                "BaseSpatialPreviewProvider plugin on GisDatasetInspector to activate map rendering."
            )

        provider_key = request.provider.strip()
        if provider_key == "default":
            provider = next(iter(self._spatial_providers.values()))
        elif provider_key in self._spatial_providers:
            provider = self._spatial_providers[provider_key]
        else:
            raise DataValidationError(
                f"Unknown spatial provider {provider_key!r}. Registered: {self.list_spatial_providers()}."
            )

        return provider.render_preview(source_path=path, request=request)

    def inspect_dataset(
        self,
        source_path: Union[str, Path],
        page: int = 1,
        page_size: int = DEFAULT_PAGE_SIZE,
        selected_columns: Optional[Sequence[str]] = None,
        filters: Optional[Sequence[AttributeFilterCondition]] = None,
        include_profiles: bool = True,
        include_rows: bool = True,
    ) -> GisInspectResponse:
        """
        Inspect schema, Tier 2 column profiles, spatial extent, and a paginated tabular slice.

        Params:
            source_path: Path to a supported Parquet, GIS vector, XML, or CSV file
            page: 1-based page number (default 1)
            page_size: Rows per page in [1, 500] (default 50)
            selected_columns: Optional subset of non-geometry columns to return in rows
            filters: Optional sequence of AttributeFilterCondition predicates
            include_profiles: Whether to compute per-column null rates, unique counts, and samples
            include_rows: Whether to load the paginated tabular preview rows
        Returns:
            Validated GisInspectResponse instance
        Raises:
            FileNotFoundError: If source_path does not exist
            DataLoadError: If the file cannot be read
            DataValidationError: If pagination, column names, or filter rules are invalid
        """
        path = self._validate_source_path(source_path)
        clean_page, clean_size = self._validate_pagination(page, page_size)
        clean_filters = self._validate_filters(filters)

        suffix = path.suffix.lower()
        if suffix in PARQUET_EXTENSIONS:
            return self._inspect_parquet(
                path=path,
                page=clean_page,
                page_size=clean_size,
                selected_columns=selected_columns,
                filters=clean_filters,
                include_profiles=include_profiles,
                include_rows=include_rows,
            )

        if suffix == ".csv":
            return self._inspect_csv(
                path=path,
                page=clean_page,
                page_size=clean_size,
                selected_columns=selected_columns,
                filters=clean_filters,
                include_profiles=include_profiles,
                include_rows=include_rows,
            )

        if suffix == ".xml":
            return self._inspect_xml(
                path=path,
                page=clean_page,
                page_size=clean_size,
                selected_columns=selected_columns,
                filters=clean_filters,
                include_profiles=include_profiles,
                include_rows=include_rows,
            )

        return self._inspect_vector(
            path=path,
            page=clean_page,
            page_size=clean_size,
            selected_columns=selected_columns,
            filters=clean_filters,
            include_profiles=include_profiles,
            include_rows=include_rows,
        )

    # ------------------ Helper Functions ------------------

    # ------ input validation helpers ------

    @staticmethod
    def _validate_source_path(source_path: Union[str, Path]) -> Path:
        """
        Validate that source_path exists on disk and has an inspectable extension.

        Params:
            source_path: File path string or Path
        Returns:
            Resolved Path object
        Raises:
            FileNotFoundError: If file does not exist
            DataValidationError: If path is empty or extension is unsupported
        """
        if source_path is None or len(str(source_path).strip()) == 0:
            raise DataValidationError("source_path must be a non-empty file path.")

        path = Path(source_path).expanduser().resolve()
        suffix = path.suffix.lower()
        if not path.is_file():
            raise FileNotFoundError(f"GIS dataset file not found: {path}")
        if suffix not in INSPECTABLE_EXTENSIONS:
            raise DataValidationError(
                f"Unsupported extension {suffix!r}. Supported: {sorted(INSPECTABLE_EXTENSIONS)}."
            )
        return path

    @staticmethod
    def _validate_pagination(page: int, page_size: int) -> Tuple[int, int]:
        """
        Validate 1-based page index and bounded page_size.

        Params:
            page: Requested 1-based page index
            page_size: Requested rows per page
        Returns:
            Tuple of (page_int, page_size_int)
        Raises:
            DataValidationError: If page < 1 or page_size outside [1, MAX_PAGE_SIZE]
        """
        if isinstance(page, bool) or not isinstance(page, int) or page < 1:
            raise DataValidationError("page must be an integer >= 1.")
        if isinstance(page_size, bool) or not isinstance(page_size, int) or not (1 <= page_size <= MAX_PAGE_SIZE):
            raise DataValidationError(f"page_size must be an integer between 1 and {MAX_PAGE_SIZE}.")
        return page, page_size

    @staticmethod
    def _validate_filters(
        filters: Optional[Sequence[AttributeFilterCondition]],
    ) -> List[AttributeFilterCondition]:
        """
        Normalize optional filter sequence into validated AttributeFilterCondition instances.

        Params:
            filters: Optional sequence of conditions or dicts
        Returns:
            List of validated AttributeFilterCondition models
        Raises:
            DataValidationError: If any filter condition fails Pydantic validation
        """
        if filters is None or len(filters) == 0:
            return []

        validated: List[AttributeFilterCondition] = []
        for item in filters:
            try:
                model = (
                    item.model_copy(deep=True)
                    if isinstance(item, AttributeFilterCondition)
                    else AttributeFilterCondition.model_validate(item)
                )
                validated.append(model)
            except Exception as exc:
                raise DataValidationError(f"Invalid attribute filter: {exc}") from exc
        return validated

    @staticmethod
    def _resolve_selected_columns(
        available_non_geom: Sequence[str],
        selected_columns: Optional[Sequence[str]],
        geometry_column: Optional[str],
    ) -> List[str]:
        """
        Validate requested display columns against available non-geometry schema columns.

        Params:
            available_non_geom: Ordered non-geometry columns present in dataset
            selected_columns: Optional user-requested column subset
            geometry_column: Name of geometry column excluded from tabular previews
        Returns:
            Ordered list of validated non-geometry column names
        Raises:
            DataValidationError: If any requested column does not exist or zero columns remain
        """
        avail_list = list(available_non_geom)
        if selected_columns is None or len(selected_columns) == 0:
            return avail_list

        avail_set = set(avail_list)
        cleaned: List[str] = []
        for raw_col in selected_columns:
            col = str(raw_col).strip()
            if col == geometry_column or len(col) == 0:
                continue
            if col not in avail_set:
                raise DataValidationError(f"Requested column '{col}' does not exist in dataset.")
            if col not in cleaned:
                cleaned.append(col)

        if len(cleaned) == 0:
            raise DataValidationError("Select at least one non-geometry column to inspect.")
        return cleaned

    @staticmethod
    def _validate_filter_columns(
        available_non_geom: Sequence[str],
        filters: Sequence[AttributeFilterCondition],
    ) -> List[str]:
        """
        Verify every attribute filter targets a valid non-geometry column and return unique names.

        Params:
            available_non_geom: Available non-geometry schema columns
            filters: Validated attribute filter list
        Returns:
            Ordered list of unique column names referenced by filters
        Raises:
            DataValidationError: If any filter references an unknown column
        """
        avail_set = set(available_non_geom)
        cols: List[str] = []
        for cond in filters:
            if cond.column not in avail_set:
                raise DataValidationError(f"Filter column '{cond.column}' does not exist in dataset.")
            if cond.column not in cols:
                cols.append(cond.column)
        return cols

    # ------ GeoParquet fast-path engine (PyArrow with Pandas/GeoPandas fallback) ------

    def _inspect_parquet(
        self,
        path: Path,
        page: int,
        page_size: int,
        selected_columns: Optional[Sequence[str]],
        filters: List[AttributeFilterCondition],
        include_profiles: bool,
        include_rows: bool,
    ) -> GisInspectResponse:
        """
        Inspect a Parquet/GeoParquet file using PyArrow footer metadata and row-group pruning.

        Params:
            path: Resolved .parquet/.pq/.geoparquet file Path
            page: 1-based page number
            page_size: Rows per page
            selected_columns: Optional subset of non-geometry display columns
            filters: Validated attribute filter conditions
            include_profiles: Whether to compute column profiles
            include_rows: Whether to load paginated rows
        Returns:
            Validated GisInspectResponse instance
        Raises:
            DataLoadError: If reading the Parquet file fails
            DataValidationError: If selected_columns or filters are invalid
        """
        try:
            import pyarrow.parquet as pq
        except ImportError:
            _log.warning("pyarrow is not installed; falling back to GeoPandas/Pandas Parquet inspection.")
            return self._inspect_parquet_fallback(
                path, page, page_size, selected_columns, filters, include_profiles, include_rows
            )

        try:
            pf = pq.ParquetFile(path)
        except Exception as exc:
            _log.error(f"Failed to open Parquet file '{path}': {exc}")
            raise DataLoadError(f"Failed to open Parquet file '{path.name}': {exc}") from exc

        total_rows = int(pf.metadata.num_rows)
        arrow_schema = pf.schema_arrow
        geo_meta = self._parse_geoparquet_metadata(arrow_schema)
        geom_col = geo_meta["geometry_column"]
        geom_type = geo_meta["geometry_type"]
        crs_str = geo_meta["crs"]
        bbox_native = geo_meta["bbox_native"]

        all_names = list(arrow_schema.names)
        if geom_col is None and "geometry" in all_names:
            geom_col = "geometry"

        non_geom_cols = [name for name in all_names if name != geom_col]
        active_cols = self._resolve_selected_columns(non_geom_cols, selected_columns, geom_col)
        filter_cols = self._validate_filter_columns(non_geom_cols, filters)

        profile_sample_size = 0
        profile_sampled = False
        if include_profiles:
            columns, profile_sample_size, profile_sampled = self._profile_parquet_columns(
                pf=pf,
                geom_col=geom_col,
                non_geom_cols=non_geom_cols,
                total_rows=total_rows,
            )
        else:
            columns = [
                ColumnProfileModel(
                    name=field.name,
                    dtype=str(field.type),
                    is_geometry=(field.name == geom_col),
                )
                for field in arrow_schema
            ]

        filtered_rows = total_rows
        page_rows: List[Dict[str, Any]] = []
        if include_rows and total_rows > 0:
            if len(filters) == 0:
                page_df = self._read_parquet_page_unfiltered(pf, active_cols, page, page_size)
                page_rows = self._dataframe_to_json_records(page_df)
            else:
                page_df, filtered_rows = self._read_parquet_page_filtered(
                    pf=pf,
                    selected_cols=active_cols,
                    filter_cols=filter_cols,
                    filters=filters,
                    page=page,
                    page_size=page_size,
                )
                page_rows = self._dataframe_to_json_records(page_df)
        elif not include_rows and len(filters) > 0 and total_rows > 0:
            _, filtered_rows = self._read_parquet_page_filtered(
                pf=pf,
                selected_cols=[],
                filter_cols=filter_cols,
                filters=filters,
                page=1,
                page_size=1,
            )

        total_pages = max(1, int(math.ceil(filtered_rows / float(page_size))))
        extent = self._build_spatial_extent(
            crs_str=crs_str,
            bbox_native=bbox_native,
            has_geometry=(geom_col is not None),
        )

        return GisInspectResponse(
            file_name=path.name,
            file_format="parquet",
            engine="pyarrow",
            crs=crs_str,
            geometry_column=geom_col,
            geometry_type=geom_type,
            has_geometry=(geom_col is not None),
            total_rows=total_rows,
            filtered_rows=filtered_rows,
            page=min(page, total_pages),
            page_size=page_size,
            total_pages=total_pages,
            profile_sampled=profile_sampled,
            profile_sample_size=profile_sample_size,
            spatial_extent=extent,
            available_spatial_providers=self.list_spatial_providers(),
            columns=columns,
            selected_columns=active_cols,
            rows=page_rows,
        )

    def _inspect_parquet_fallback(
        self,
        path: Path,
        page: int,
        page_size: int,
        selected_columns: Optional[Sequence[str]],
        filters: List[AttributeFilterCondition],
        include_profiles: bool,
        include_rows: bool,
    ) -> GisInspectResponse:
        """
        Fallback Parquet inspector using GeoPandas/Pandas when PyArrow is unavailable.

        Params:
            path: Parquet file Path
            page: 1-based page index
            page_size: Rows per page
            selected_columns: Optional display columns
            filters: Validated attribute filters
            include_profiles: Compute column profiles flag
            include_rows: Return paginated rows flag
        Returns:
            Validated GisInspectResponse instance
        Raises:
            DataLoadError: If Parquet reading fails
            DataValidationError: If columns or filters are invalid
        """
        try:
            df: Union[gpd.GeoDataFrame, pd.DataFrame] = gpd.read_parquet(path)
        except Exception:
            try:
                df = pd.read_parquet(path)
            except Exception as exc:
                raise DataLoadError(f"Failed to read Parquet file '{path.name}': {exc}") from exc

        return self._inspect_in_memory_frame(
            df=df,
            file_name=path.name,
            file_format="parquet",
            engine="pandas_parquet",
            page=page,
            page_size=page_size,
            selected_columns=selected_columns,
            filters=filters,
            include_profiles=include_profiles,
            include_rows=include_rows,
        )

    @staticmethod
    def _parse_geoparquet_metadata(arrow_schema: Any) -> Dict[str, Any]:
        """
        Extract geometry column, geometry type, CRS, and native bbox from GeoParquet schema metadata.

        Params:
            arrow_schema: PyArrow Schema object
        Returns:
            Dictionary with keys 'geometry_column', 'geometry_type', 'crs', 'bbox_native'
        Raises:
            None
        """
        result: Dict[str, Any] = {
            "geometry_column": None,
            "geometry_type": None,
            "crs": None,
            "bbox_native": None,
        }
        metadata = getattr(arrow_schema, "metadata", None)
        if not metadata or b"geo" not in metadata:
            return result

        try:
            geo = json.loads(metadata[b"geo"].decode("utf-8"))
            primary = geo.get("primary_column")
            cols_meta = geo.get("columns", {})
            if primary and primary in cols_meta:
                result["geometry_column"] = str(primary)
                col_info = cols_meta[primary]
                geom_types = col_info.get("geometry_types")
                if isinstance(geom_types, list) and len(geom_types) > 0:
                    result["geometry_type"] = ", ".join(str(t) for t in geom_types)
                raw_crs = col_info.get("crs")
                result["crs"] = GisDatasetInspector._format_crs(raw_crs) if raw_crs is not None else CRS_WGS84
                raw_bbox = col_info.get("bbox")
                if isinstance(raw_bbox, list) and len(raw_bbox) >= 4:
                    result["bbox_native"] = [float(v) for v in raw_bbox[:4]]
        except Exception as exc:
            _log.warning(f"Could not parse GeoParquet metadata cleanly: {exc}")

        return result

    def _profile_parquet_columns(
        self,
        pf: Any,
        geom_col: Optional[str],
        non_geom_cols: List[str],
        total_rows: int,
    ) -> Tuple[List[ColumnProfileModel], int, bool]:
        """
        Compute Parquet column profiles using footer metadata plus a bounded non-geometry sample.

        Params:
            pf: Open pyarrow.parquet.ParquetFile
            geom_col: Geometry column name or None
            non_geom_cols: Non-geometry column names
            total_rows: Total rows from Parquet footer
        Returns:
            Tuple of (column_profiles, sample_row_count, is_sampled_flag)
        Raises:
            None
        """
        sample_df = pd.DataFrame()
        if total_rows > 0 and len(non_geom_cols) > 0:
            chunks: List[pd.DataFrame] = []
            collected = 0
            for batch in pf.iter_batches(batch_size=min(8192, self._profile_sample_rows), columns=non_geom_cols):
                batch_df = batch.to_pandas()
                remaining = self._profile_sample_rows - collected
                if len(batch_df) > remaining:
                    batch_df = batch_df.iloc[:remaining]
                chunks.append(batch_df)
                collected += len(batch_df)
                if collected >= self._profile_sample_rows:
                    break
            if len(chunks) > 0:
                sample_df = pd.concat(chunks, ignore_index=True)

        sample_size = len(sample_df)
        is_sampled = total_rows > sample_size
        footer_nulls = self._extract_parquet_footer_nulls(pf)

        profiles: List[ColumnProfileModel] = []
        for field in pf.schema_arrow:
            col_name = field.name
            is_geom = col_name == geom_col
            if is_geom:
                null_cnt = footer_nulls.get(col_name)
                null_rate = round((null_cnt / total_rows) * 100.0, 2) if (null_cnt is not None and total_rows > 0) else None
                profiles.append(
                    ColumnProfileModel(
                        name=col_name,
                        dtype=str(field.type),
                        is_geometry=True,
                        null_count=null_cnt,
                        null_rate_pct=null_rate,
                        non_null_count=(total_rows - null_cnt) if null_cnt is not None else None,
                    )
                )
                continue

            profile = self._profile_series(
                name=col_name,
                dtype_label=str(field.type),
                series=sample_df[col_name] if col_name in sample_df.columns else pd.Series(dtype=object),
                exact_null_count=footer_nulls.get(col_name),
                total_rows_for_exact_nulls=total_rows,
            )
            profiles.append(profile)

        return profiles, sample_size, is_sampled

    @staticmethod
    def _extract_parquet_footer_nulls(pf: Any) -> Dict[str, int]:
        """
        Sum exact per-column null counts from Parquet row-group statistics when present on all row groups.

        Params:
            pf: Open pyarrow.parquet.ParquetFile
        Returns:
            Dictionary mapping column name to exact integer null count
        Raises:
            None
        """
        meta = pf.metadata
        if meta is None or meta.num_row_groups == 0:
            return {}

        null_map: Dict[str, int] = {}
        num_rgs = meta.num_row_groups
        for col_idx in range(meta.num_columns):
            col_name = meta.schema.column(col_idx).name
            total_nulls = 0
            all_have_stats = True
            for rg_idx in range(num_rgs):
                col_chunk = meta.row_group(rg_idx).column(col_idx)
                if not col_chunk.is_stats_set or col_chunk.statistics is None or not col_chunk.statistics.has_null_count:
                    all_have_stats = False
                    break
                total_nulls += int(col_chunk.statistics.null_count)
            if all_have_stats:
                null_map[col_name] = total_nulls
        return null_map

    @staticmethod
    def _read_parquet_page_unfiltered(
        pf: Any,
        columns: List[str],
        page: int,
        page_size: int,
    ) -> pd.DataFrame:
        """
        Seek directly to the Parquet row groups covering [offset, offset + page_size) without scanning earlier groups.

        Params:
            pf: Open pyarrow.parquet.ParquetFile
            columns: Selected non-geometry column names
            page: 1-based page index
            page_size: Rows per page
        Returns:
            DataFrame containing only the requested page slice
        Raises:
            None
        """
        if len(columns) == 0 or pf.metadata.num_rows == 0:
            return pd.DataFrame(columns=columns)

        offset = (page - 1) * page_size
        target_end = offset + page_size
        chunks: List[pd.DataFrame] = []
        cursor = 0

        for rg_idx in range(pf.metadata.num_row_groups):
            rg_rows = int(pf.metadata.row_group(rg_idx).num_rows)
            rg_end = cursor + rg_rows
            if rg_end <= offset:
                cursor = rg_end
                continue
            if cursor >= target_end:
                break

            rg_df = pf.read_row_group(rg_idx, columns=columns).to_pandas()
            local_start = max(0, offset - cursor)
            local_end = min(rg_rows, target_end - cursor)
            chunks.append(rg_df.iloc[local_start:local_end])
            cursor = rg_end

        if len(chunks) == 0:
            return pd.DataFrame(columns=columns)
        return pd.concat(chunks, ignore_index=True)

    def _read_parquet_page_filtered(
        self,
        pf: Any,
        selected_cols: List[str],
        filter_cols: List[str],
        filters: List[AttributeFilterCondition],
        page: int,
        page_size: int,
    ) -> Tuple[pd.DataFrame, int]:
        """
        Stream Parquet batches with column pruning, apply attribute filters, and retain only the target page.

        Params:
            pf: Open pyarrow.parquet.ParquetFile
            selected_cols: Non-geometry display columns
            filter_cols: Columns referenced by filters
            filters: Validated attribute filter predicates
            page: 1-based page index
            page_size: Rows per page
        Returns:
            Tuple of (page_dataframe, total_matched_rows)
        Raises:
            DataValidationError: If any filter predicate fails evaluation
        """
        read_cols = list(dict.fromkeys(selected_cols + filter_cols))
        offset = (page - 1) * page_size
        target_end = offset + page_size

        matched_total = 0
        collected: List[pd.DataFrame] = []

        for batch in pf.iter_batches(batch_size=self._stream_batch_size, columns=read_cols):
            batch_df = batch.to_pandas()
            filtered = apply_attribute_filters(batch_df, filters)
            n_match = len(filtered)
            if n_match == 0:
                continue

            batch_start = matched_total
            batch_end = matched_total + n_match
            if len(selected_cols) > 0 and batch_end > offset and batch_start < target_end:
                local_start = max(0, offset - batch_start)
                local_end = min(n_match, target_end - batch_start)
                collected.append(filtered[selected_cols].iloc[local_start:local_end])

            matched_total = batch_end

        page_df = (
            pd.concat(collected, ignore_index=True)
            if len(collected) > 0
            else pd.DataFrame(columns=selected_cols)
        )
        return page_df, matched_total

    # ------ XML inspector (OGR spatial layer probe -> streaming ElementTree fallback) ------

    def _inspect_xml(
        self,
        path: Path,
        page: int,
        page_size: int,
        selected_columns: Optional[Sequence[str]],
        filters: List[AttributeFilterCondition],
        include_profiles: bool,
        include_rows: bool,
    ) -> GisInspectResponse:
        """
        Inspect ALKIS NAS, CityGML, GML-in-XML, or generic structured XML with bounded memory.
        Attempts OGR spatial driver inspection first, falling back to streaming ET.iterparse.

        Params:
            path: Resolved .xml file Path
            page: 1-based page index
            page_size: Rows per page
            selected_columns: Optional display columns
            filters: Validated attribute filters
            include_profiles: Compute column profiles flag
            include_rows: Return paginated rows flag
        Returns:
            Validated GisInspectResponse instance
        Raises:
            DataLoadError: If XML file is malformed or unreadable
            DataValidationError: If columns or filters are invalid
        """
        ogr_layer = self._detect_preferred_xml_ogr_layer(path)
        if ogr_layer is not None:
            try:
                return self._inspect_vector(
                    path=path,
                    page=page,
                    page_size=page_size,
                    selected_columns=selected_columns,
                    filters=filters,
                    include_profiles=include_profiles,
                    include_rows=include_rows,
                    layer=ogr_layer,
                )
            except DataValidationError:
                raise
            except Exception as exc:
                _log.warning(f"OGR XML inspection fell back to streaming ElementTree for '{path.name}': {exc}")

        return self._inspect_xml_streaming(
            path=path,
            page=page,
            page_size=page_size,
            selected_columns=selected_columns,
            filters=filters,
            include_profiles=include_profiles,
            include_rows=include_rows,
        )

    @staticmethod
    def _detect_preferred_xml_ogr_layer(path: Path) -> Optional[str]:
        """
        Check whether pyogrio or Fiona can open an XML file and pick a building layer when multiple exist.

        Params:
            path: Candidate .xml Path
        Returns:
            Preferred layer name string, or None if OGR cannot open the XML file
        Raises:
            None
        """
        layers: List[str] = []
        try:
            import pyogrio
            raw_layers = pyogrio.list_layers(path)
            layers = [str(row[0]) for row in raw_layers]
        except Exception:
            try:
                import fiona
                layers = [str(name) for name in fiona.listlayers(path)]
            except Exception:
                return None

        if len(layers) == 0:
            return None

        for layer_name in layers:
            low = layer_name.lower()
            if "gebaeude" in low or "building" in low:
                return layer_name
        return layers[0]

    def _inspect_xml_streaming(
        self,
        path: Path,
        page: int,
        page_size: int,
        selected_columns: Optional[Sequence[str]],
        filters: List[AttributeFilterCondition],
        include_profiles: bool,
        include_rows: bool,
    ) -> GisInspectResponse:
        """
        Stream repeating XML records via xml.etree.ElementTree.iterparse with elem.clear() for flat RAM usage.

        Params:
            path: Resolved .xml file Path
            page: 1-based page index
            page_size: Rows per page
            selected_columns: Optional display columns
            filters: Validated attribute filters
            include_profiles: Compute column profiles flag
            include_rows: Return paginated rows flag
        Returns:
            Validated GisInspectResponse instance
        Raises:
            DataLoadError: If XML parsing fails or no structured records are found
            DataValidationError: If columns or filters are invalid
        """
        record_tag, detected_crs, has_geom = self._detect_xml_record_tag(path)
        if record_tag is None:
            raise DataLoadError(f"Could not identify repeating data records in XML file '{path.name}'.")

        offset = (page - 1) * page_size
        target_end = offset + page_size

        total_rows = 0
        filtered_rows = 0
        all_columns_order: List[str] = []
        seen_cols: Set[str] = set()
        sample_records: List[Dict[str, Any]] = []
        collected_page: List[Dict[str, Any]] = []

        active_filters = list(filters)
        batch_records: List[Dict[str, Any]] = []

        def _register_keys(rec: Dict[str, Any]) -> None:
            for key in rec.keys():
                if key not in seen_cols:
                    seen_cols.add(key)
                    all_columns_order.append(key)

        def _flush_filtered_batch(records: List[Dict[str, Any]]) -> None:
            nonlocal filtered_rows
            if len(records) == 0:
                return
            batch_df = pd.DataFrame(records)
            for cond in active_filters:
                if cond.column not in batch_df.columns:
                    batch_df[cond.column] = None
            matched_df = apply_attribute_filters(batch_df, active_filters)
            n_match = len(matched_df)
            if n_match == 0:
                return
            b_start = filtered_rows
            b_end = filtered_rows + n_match
            if include_rows and b_end > offset and b_start < target_end:
                slice_df = matched_df.iloc[max(0, offset - b_start) : min(n_match, target_end - b_start)]
                collected_page.extend(self._dataframe_to_json_records(slice_df))
            filtered_rows = b_end

        try:
            for _event, elem in ET.iterparse(path, events=("end",)):
                local_name = self._strip_xml_ns(elem.tag)
                if local_name != record_tag:
                    continue

                record, rec_has_geom, rec_crs = self._flatten_xml_record(elem)
                if rec_has_geom:
                    has_geom = True
                if detected_crs is None and rec_crs is not None:
                    detected_crs = rec_crs

                elem.clear()
                if len(record) == 0:
                    continue

                total_rows += 1
                _register_keys(record)

                if include_profiles and len(sample_records) < self._profile_sample_rows:
                    sample_records.append(record)

                if len(active_filters) == 0:
                    if include_rows and offset <= (total_rows - 1) < target_end:
                        collected_page.append(record)
                    filtered_rows = total_rows
                else:
                    batch_records.append(record)
                    if len(batch_records) >= self._stream_batch_size:
                        _flush_filtered_batch(batch_records)
                        batch_records = []

            if len(batch_records) > 0:
                _flush_filtered_batch(batch_records)
        except DataValidationError:
            raise
        except ET.ParseError as exc:
            raise DataLoadError(f"Malformed XML in '{path.name}': {exc}") from exc
        except Exception as exc:
            raise DataLoadError(f"Failed to stream XML file '{path.name}': {exc}") from exc

        if total_rows == 0 or len(all_columns_order) == 0:
            raise DataLoadError(f"No readable attribute records found in XML file '{path.name}'.")

        self._validate_filter_columns(all_columns_order, active_filters)
        geom_col = "geometry" if has_geom else None
        active_cols = self._resolve_selected_columns(all_columns_order, selected_columns, geom_col)

        sample_df = (
            pd.DataFrame(sample_records, columns=all_columns_order)
            if len(sample_records) > 0
            else pd.DataFrame(columns=all_columns_order)
        )
        sample_df = self._coerce_xml_numeric_columns(sample_df)
        dtype_map = {col: str(sample_df[col].dtype) for col in all_columns_order}

        sample_size = len(sample_df)
        is_sampled = total_rows > sample_size
        columns = (
            self._build_profiles_from_df(sample_df, all_columns_order, dtype_map, geom_col, "XML/GML" if has_geom else None)
            if include_profiles
            else self._build_schema_only_columns(all_columns_order, dtype_map, geom_col, "XML/GML" if has_geom else None)
        )

        projected_rows = [
            {col: self._to_json_scalar(rec.get(col)) for col in active_cols}
            for rec in collected_page
        ]

        total_pages = max(1, int(math.ceil(filtered_rows / float(page_size))))
        crs_str = self._format_crs(detected_crs) if detected_crs else None

        return GisInspectResponse(
            file_name=path.name,
            file_format="xml",
            engine=f"xml_stream ({record_tag})",
            crs=crs_str,
            geometry_column=geom_col,
            geometry_type="XML/GML" if has_geom else None,
            has_geometry=has_geom,
            total_rows=total_rows,
            filtered_rows=filtered_rows,
            page=min(page, total_pages),
            page_size=page_size,
            total_pages=total_pages,
            profile_sampled=is_sampled,
            profile_sample_size=sample_size,
            spatial_extent=SpatialExtentModel(crs=crs_str, supports_map_preview=False),
            available_spatial_providers=self.list_spatial_providers(),
            columns=columns,
            selected_columns=active_cols,
            rows=projected_rows,
        )

    @classmethod
    def _detect_xml_record_tag(cls, path: Path) -> Tuple[Optional[str], Optional[str], bool]:
        """
        Scan the opening prefix of an XML file to detect the primary repeating record element tag.

        Params:
            path: Resolved .xml file Path
        Returns:
            Tuple of (record_local_tag_or_none, detected_crs_or_none, has_geometry_flag)
        Raises:
            DataLoadError: If XML cannot be parsed
        """
        known_lookup = {name.lower(): name for name in _KNOWN_XML_RECORD_TAGS}
        found_known: Dict[str, int] = Counter()
        candidate_counts: Dict[str, int] = Counter()
        detected_crs: Optional[str] = None
        has_geom = False
        scanned_elements = 0

        try:
            for _event, elem in ET.iterparse(path, events=("end",)):
                scanned_elements += 1
                local = cls._strip_xml_ns(elem.tag)
                low = local.lower()

                if detected_crs is None:
                    srs = elem.attrib.get("srsName")
                    if srs:
                        detected_crs = cls._extract_epsg_from_srs(srs)

                if low in _XML_GEOMETRY_LOCAL_TAGS:
                    has_geom = True
                elif low in known_lookup:
                    found_known[local] += 1
                elif len(elem) > 0 and any(child.text and child.text.strip() for child in elem):
                    candidate_counts[local] += 1

                elem.clear()
                if scanned_elements >= 4000:
                    break
        except ET.ParseError as exc:
            raise DataLoadError(f"Malformed XML in '{path.name}': {exc}") from exc

        for preferred in _KNOWN_XML_RECORD_TAGS:
            for actual_tag in found_known:
                if actual_tag.lower() == preferred.lower():
                    return actual_tag, detected_crs, has_geom

        if len(candidate_counts) > 0:
            best_tag, _ = candidate_counts.most_common(1)[0]
            return best_tag, detected_crs, has_geom

        return None, detected_crs, has_geom

    @classmethod
    def _flatten_xml_record(cls, elem: ET.Element) -> Tuple[Dict[str, Any], bool, Optional[str]]:
        """
        Flatten one XML record element into scalar key-value attributes while skipping raw geometry payloads.

        Params:
            elem: XML Element representing one record/feature
        Returns:
            Tuple of (flat_attribute_dict, has_geometry_flag, detected_crs_or_none)
        Raises:
            None
        """
        record: Dict[str, Any] = {}
        has_geom = False
        detected_crs: Optional[str] = None

        for attr_key, attr_val in elem.attrib.items():
            clean_key = cls._strip_xml_ns(attr_key)
            if clean_key.lower() == "srsname":
                detected_crs = cls._extract_epsg_from_srs(attr_val)
                continue
            if attr_val is not None and len(attr_val.strip()) > 0:
                record[f"@{clean_key}"] = attr_val.strip()

        def _walk(node: ET.Element, prefix: str) -> None:
            nonlocal has_geom, detected_crs
            for child in node:
                local = cls._strip_xml_ns(child.tag)
                low = local.lower()
                if detected_crs is None and "srsName" in child.attrib:
                    detected_crs = cls._extract_epsg_from_srs(child.attrib["srsName"])
                if low in _XML_GEOMETRY_LOCAL_TAGS:
                    has_geom = True
                    continue

                field_name = f"{prefix}.{local}" if prefix else local
                text = child.text.strip() if child.text else ""
                if len(child) == 0:
                    if text:
                        if field_name in record:
                            record[field_name] = f"{record[field_name]}, {text}"
                        else:
                            record[field_name] = text
                    elif child.attrib:
                        for ak, av in child.attrib.items():
                            clean_ak = cls._strip_xml_ns(ak)
                            if av and clean_ak.lower() != "srsname":
                                record[f"{field_name}@{clean_ak}"] = av.strip()
                else:
                    if text:
                        record[field_name] = text
                    _walk(child, field_name)

        _walk(elem, "")
        return record, has_geom, detected_crs

    @staticmethod
    def _strip_xml_ns(tag: str) -> str:
        """
        Remove Clark-notation XML namespace prefix '{uri}local' and return 'local'.

        Params:
            tag: Raw XML element tag or attribute name
        Returns:
            Local name string without namespace
        Raises:
            None
        """
        if "}" in tag:
            return tag.rsplit("}", 1)[-1]
        return tag

    @staticmethod
    def _extract_epsg_from_srs(srs_name: str) -> Optional[str]:
        """
        Extract an EPSG authority string (e.g., 'EPSG:25832') from an OGC URN or URL srsName.

        Params:
            srs_name: Raw GML srsName attribute string
        Returns:
            EPSG string or raw srs_name if non-empty
        Raises:
            None
        """
        match = re.search(r"EPSG[:/]+(?:\d+\.\d+[:/]+)?(\d+)", str(srs_name), flags=re.IGNORECASE)
        if match:
            return f"EPSG:{match.group(1)}"
        clean = str(srs_name).strip()
        return clean if len(clean) > 0 else None

    @staticmethod
    def _coerce_xml_numeric_columns(df: pd.DataFrame) -> pd.DataFrame:
        """
        Convert XML string columns whose non-null values are purely numeric into numeric dtypes for profiling.

        Params:
            df: Sampled XML attribute DataFrame
        Returns:
            DataFrame with numeric columns coerced where lossless
        Raises:
            None
        """
        result = df.copy()
        for col in result.columns:
            non_null = result[col].dropna()
            if len(non_null) == 0:
                continue
            numeric = pd.to_numeric(non_null, errors="coerce")
            if numeric.notna().all():
                result[col] = pd.to_numeric(result[col], errors="coerce")
        return result

    # ------ Vector GIS engine (pyogrio -> Fiona -> GeoPandas fallback) ------

    def _inspect_vector(
        self,
        path: Path,
        page: int,
        page_size: int,
        selected_columns: Optional[Sequence[str]],
        filters: List[AttributeFilterCondition],
        include_profiles: bool,
        include_rows: bool,
        layer: Optional[str] = None,
    ) -> GisInspectResponse:
        """
        Inspect vector GIS files (.gpkg, .shp, .geojson, .gml, .fgb, .kml) preferring pyogrio, then Fiona, then GeoPandas.

        Params:
            path: Resolved vector GIS file Path
            page: 1-based page index
            page_size: Rows per page
            selected_columns: Optional non-geometry display columns
            filters: Validated attribute filter conditions
            include_profiles: Whether to compute column profiles
            include_rows: Whether to load paginated rows
            layer: Optional explicit OGR layer name
        Returns:
            Validated GisInspectResponse instance
        Raises:
            DataLoadError: If reading the vector file fails
            DataValidationError: If selected_columns or filters are invalid
        """
        try:
            import pyogrio  # noqa: F401
            return self._inspect_vector_pyogrio(
                path, page, page_size, selected_columns, filters, include_profiles, include_rows, layer=layer
            )
        except ImportError:
            pass

        try:
            import fiona  # noqa: F401
            return self._inspect_vector_fiona(
                path, page, page_size, selected_columns, filters, include_profiles, include_rows, layer=layer
            )
        except ImportError:
            pass

        return self._inspect_vector_geopandas(
            path, page, page_size, selected_columns, filters, include_profiles, include_rows, layer=layer
        )

    def _inspect_vector_pyogrio(
        self,
        path: Path,
        page: int,
        page_size: int,
        selected_columns: Optional[Sequence[str]],
        filters: List[AttributeFilterCondition],
        include_profiles: bool,
        include_rows: bool,
        layer: Optional[str] = None,
    ) -> GisInspectResponse:
        """
        Inspect vector files via pyogrio with read_geometry=False for zero-geometry overhead.

        Params:
            path: Vector file Path
            page: 1-based page index
            page_size: Rows per page
            selected_columns: Optional display columns
            filters: Validated attribute filters
            include_profiles: Compute column profiles flag
            include_rows: Return paginated rows flag
            layer: Optional explicit OGR layer name
        Returns:
            Validated GisInspectResponse instance
        Raises:
            DataLoadError: If pyogrio fails to read file metadata or rows
            DataValidationError: If columns or filters are invalid
        """
        import pyogrio

        layer_kwargs: Dict[str, Any] = {"layer": layer} if layer is not None else {}
        try:
            info = pyogrio.read_info(path, **layer_kwargs)
        except Exception as exc:
            raise DataLoadError(f"pyogrio failed to read metadata for '{path.name}': {exc}") from exc

        fields = list(info.get("fields", []))
        dtypes = [str(d) for d in info.get("dtypes", ["object"] * len(fields))]
        dtype_map = dict(zip(fields, dtypes))
        geom_col = str(info.get("geometry_name") or "geometry")
        geom_type = str(info.get("geometry_type")) if info.get("geometry_type") else None
        crs_str = self._format_crs(info.get("crs"))
        raw_total = info.get("features")
        total_rows = int(raw_total) if raw_total is not None and int(raw_total) >= 0 else None
        raw_bounds = info.get("total_bounds")
        bbox_native = [float(v) for v in raw_bounds[:4]] if raw_bounds is not None and len(raw_bounds) >= 4 else None

        active_cols = self._resolve_selected_columns(fields, selected_columns, geom_col)
        filter_cols = self._validate_filter_columns(fields, filters)

        sample_size = 0
        is_sampled = False
        if include_profiles and len(fields) > 0:
            sample_df = pyogrio.read_dataframe(
                path,
                read_geometry=False,
                max_features=self._profile_sample_rows,
                **layer_kwargs,
            )
            sample_size = len(sample_df)
            is_sampled = total_rows is not None and total_rows > sample_size
            columns = self._build_profiles_from_df(sample_df, fields, dtype_map, geom_col, geom_type)
        else:
            columns = self._build_schema_only_columns(fields, dtype_map, geom_col, geom_type)

        filtered_rows = total_rows if total_rows is not None else sample_size
        page_rows: List[Dict[str, Any]] = []
        if include_rows and len(active_cols) > 0:
            if len(filters) == 0:
                offset = (page - 1) * page_size
                page_df = pyogrio.read_dataframe(
                    path,
                    read_geometry=False,
                    columns=active_cols,
                    skip_features=offset,
                    max_features=page_size,
                    **layer_kwargs,
                )
                page_rows = self._dataframe_to_json_records(page_df)
                if total_rows is None:
                    # Keep next-page navigation enabled when streaming formats report unknown feature count
                    observed = offset + len(page_df) + (1 if len(page_df) == page_size else 0)
                    filtered_rows = max(filtered_rows, observed)
            else:
                read_cols = list(dict.fromkeys(active_cols + filter_cols))
                full_attr_df = pyogrio.read_dataframe(path, read_geometry=False, columns=read_cols, **layer_kwargs)
                if total_rows is None:
                    total_rows = len(full_attr_df)
                matched = apply_attribute_filters(full_attr_df, filters)
                filtered_rows = len(matched)
                offset = (page - 1) * page_size
                page_rows = self._dataframe_to_json_records(matched[active_cols].iloc[offset : offset + page_size])
        elif not include_rows and len(filters) > 0:
            full_attr_df = pyogrio.read_dataframe(path, read_geometry=False, columns=filter_cols, **layer_kwargs)
            if total_rows is None:
                total_rows = len(full_attr_df)
            filtered_rows = len(apply_attribute_filters(full_attr_df, filters))

        total_pages = max(1, int(math.ceil(filtered_rows / float(page_size))))
        extent = self._build_spatial_extent(crs_str=crs_str, bbox_native=bbox_native, has_geometry=True)
        engine_label = f"pyogrio ({layer})" if layer else "pyogrio"

        return GisInspectResponse(
            file_name=path.name,
            file_format=path.suffix.lower().lstrip("."),
            engine=engine_label,
            crs=crs_str,
            geometry_column=geom_col,
            geometry_type=geom_type,
            has_geometry=True,
            total_rows=total_rows,
            filtered_rows=filtered_rows,
            page=min(page, total_pages),
            page_size=page_size,
            total_pages=total_pages,
            profile_sampled=is_sampled,
            profile_sample_size=sample_size,
            spatial_extent=extent,
            available_spatial_providers=self.list_spatial_providers(),
            columns=columns,
            selected_columns=active_cols,
            rows=page_rows,
        )

    def _inspect_vector_fiona(
        self,
        path: Path,
        page: int,
        page_size: int,
        selected_columns: Optional[Sequence[str]],
        filters: List[AttributeFilterCondition],
        include_profiles: bool,
        include_rows: bool,
        layer: Optional[str] = None,
    ) -> GisInspectResponse:
        """
        Inspect vector GIS files via Fiona, streaming properties without constructing Shapely geometries.

        Params:
            path: Vector file Path
            page: 1-based page index
            page_size: Rows per page
            selected_columns: Optional display columns
            filters: Validated attribute filters
            include_profiles: Compute column profiles flag
            include_rows: Return paginated rows flag
            layer: Optional explicit OGR layer name
        Returns:
            Validated GisInspectResponse instance
        Raises:
            DataLoadError: If Fiona fails to open or iterate over the dataset
            DataValidationError: If columns or filters are invalid
        """
        import fiona

        open_kwargs: Dict[str, Any] = {"layer": layer} if layer is not None else {}
        try:
            with fiona.open(path, **open_kwargs) as src:
                props_schema = dict(src.schema.get("properties", {}))
                fields = list(props_schema.keys())
                dtype_map = {k: str(v) for k, v in props_schema.items()}
                geom_col = "geometry"
                geom_type = str(src.schema.get("geometry")) if src.schema.get("geometry") else None
                crs_str = self._format_crs(src.crs_wkt or src.crs)
                try:
                    total_rows: Optional[int] = len(src)
                except TypeError:
                    total_rows = None
                try:
                    bounds = src.bounds
                    bbox_native = [float(v) for v in bounds[:4]] if bounds is not None else None
                except Exception:
                    bbox_native = None

                active_cols = self._resolve_selected_columns(fields, selected_columns, geom_col)
                filter_cols = self._validate_filter_columns(fields, filters)

                sample_size = 0
                is_sampled = False
                if include_profiles and len(fields) > 0:
                    sample_records = [
                        dict(feat["properties"])
                        for feat in itertools.islice(src, self._profile_sample_rows)
                    ]
                    sample_df = pd.DataFrame(sample_records, columns=fields)
                    sample_size = len(sample_df)
                    is_sampled = total_rows is not None and total_rows > sample_size
                    columns = self._build_profiles_from_df(sample_df, fields, dtype_map, geom_col, geom_type)
                else:
                    columns = self._build_schema_only_columns(fields, dtype_map, geom_col, geom_type)

                filtered_rows = total_rows if total_rows is not None else sample_size
                page_rows: List[Dict[str, Any]] = []
                if include_rows and len(active_cols) > 0:
                    offset = (page - 1) * page_size
                    if len(filters) == 0:
                        sliced = [
                            {col: feat["properties"].get(col) for col in active_cols}
                            for feat in itertools.islice(src, offset, offset + page_size)
                        ]
                        page_rows = self._dataframe_to_json_records(pd.DataFrame(sliced, columns=active_cols))
                        if total_rows is None:
                            observed = offset + len(page_rows) + (1 if len(page_rows) == page_size else 0)
                            filtered_rows = max(filtered_rows, observed)
                    else:
                        page_df, filtered_rows, counted_total = self._stream_fiona_filtered(
                            src=src,
                            selected_cols=active_cols,
                            filter_cols=filter_cols,
                            filters=filters,
                            page=page,
                            page_size=page_size,
                        )
                        if total_rows is None:
                            total_rows = counted_total
                        page_rows = self._dataframe_to_json_records(page_df)
                elif not include_rows and len(filters) > 0:
                    _, filtered_rows, counted_total = self._stream_fiona_filtered(
                        src=src,
                        selected_cols=[],
                        filter_cols=filter_cols,
                        filters=filters,
                        page=1,
                        page_size=1,
                    )
                    if total_rows is None:
                        total_rows = counted_total
        except DataValidationError:
            raise
        except Exception as exc:
            raise DataLoadError(f"Fiona failed to inspect '{path.name}': {exc}") from exc

        total_pages = max(1, int(math.ceil(filtered_rows / float(page_size))))
        extent = self._build_spatial_extent(crs_str=crs_str, bbox_native=bbox_native, has_geometry=True)
        engine_label = f"fiona ({layer})" if layer else "fiona"

        return GisInspectResponse(
            file_name=path.name,
            file_format=path.suffix.lower().lstrip("."),
            engine=engine_label,
            crs=crs_str,
            geometry_column=geom_col,
            geometry_type=geom_type,
            has_geometry=True,
            total_rows=total_rows,
            filtered_rows=filtered_rows,
            page=min(page, total_pages),
            page_size=page_size,
            total_pages=total_pages,
            profile_sampled=is_sampled,
            profile_sample_size=sample_size,
            spatial_extent=extent,
            available_spatial_providers=self.list_spatial_providers(),
            columns=columns,
            selected_columns=active_cols,
            rows=page_rows,
        )

    def _stream_fiona_filtered(
        self,
        src: Any,
        selected_cols: List[str],
        filter_cols: List[str],
        filters: List[AttributeFilterCondition],
        page: int,
        page_size: int,
    ) -> Tuple[pd.DataFrame, int, int]:
        """
        Stream Fiona feature properties in bounded batches, filtering and retaining only the target page.

        Params:
            src: Open Fiona collection
            selected_cols: Display columns
            filter_cols: Filter columns
            filters: Validated attribute filter predicates
            page: 1-based page index
            page_size: Rows per page
        Returns:
            Tuple of (page_df, matched_total, scanned_total)
        Raises:
            DataValidationError: If any filter predicate fails evaluation
        """
        read_cols = list(dict.fromkeys(selected_cols + filter_cols))
        offset = (page - 1) * page_size
        target_end = offset + page_size

        matched_total = 0
        scanned_total = 0
        collected: List[pd.DataFrame] = []
        batch_records: List[Dict[str, Any]] = []

        def _flush_batch(records: List[Dict[str, Any]]) -> None:
            nonlocal matched_total
            batch_df = pd.DataFrame(records, columns=read_cols)
            filtered = apply_attribute_filters(batch_df, filters)
            n_match = len(filtered)
            if n_match == 0:
                return
            batch_start = matched_total
            batch_end = matched_total + n_match
            if len(selected_cols) > 0 and batch_end > offset and batch_start < target_end:
                local_start = max(0, offset - batch_start)
                local_end = min(n_match, target_end - batch_start)
                collected.append(filtered[selected_cols].iloc[local_start:local_end])
            matched_total = batch_end

        for feat in src:
            scanned_total += 1
            props = feat["properties"]
            batch_records.append({col: props.get(col) for col in read_cols})
            if len(batch_records) >= self._stream_batch_size:
                _flush_batch(batch_records)
                batch_records = []

        if len(batch_records) > 0:
            _flush_batch(batch_records)

        page_df = (
            pd.concat(collected, ignore_index=True)
            if len(collected) > 0
            else pd.DataFrame(columns=selected_cols)
        )
        return page_df, matched_total, scanned_total

    def _inspect_vector_geopandas(
        self,
        path: Path,
        page: int,
        page_size: int,
        selected_columns: Optional[Sequence[str]],
        filters: List[AttributeFilterCondition],
        include_profiles: bool,
        include_rows: bool,
        layer: Optional[str] = None,
    ) -> GisInspectResponse:
        """
        Fallback vector inspector using GeoPandas when neither pyogrio nor Fiona is installed.

        Params:
            path: Vector file Path
            page: 1-based page index
            page_size: Rows per page
            selected_columns: Optional display columns
            filters: Validated attribute filters
            include_profiles: Compute column profiles flag
            include_rows: Return paginated rows flag
            layer: Optional explicit OGR layer name
        Returns:
            Validated GisInspectResponse instance
        Raises:
            DataLoadError: If GeoPandas fails to read the file
            DataValidationError: If columns or filters are invalid
        """
        read_kwargs: Dict[str, Any] = {"layer": layer} if layer is not None else {}
        try:
            gdf = gpd.read_file(path, **read_kwargs)
        except Exception as exc:
            raise DataLoadError(f"GeoPandas failed to read '{path.name}': {exc}") from exc

        return self._inspect_in_memory_frame(
            df=gdf,
            file_name=path.name,
            file_format=path.suffix.lower().lstrip("."),
            engine=f"geopandas ({layer})" if layer else "geopandas",
            page=page,
            page_size=page_size,
            selected_columns=selected_columns,
            filters=filters,
            include_profiles=include_profiles,
            include_rows=include_rows,
        )

    def _inspect_in_memory_frame(
        self,
        df: Union[gpd.GeoDataFrame, pd.DataFrame],
        file_name: str,
        file_format: str,
        engine: str,
        page: int,
        page_size: int,
        selected_columns: Optional[Sequence[str]],
        filters: List[AttributeFilterCondition],
        include_profiles: bool,
        include_rows: bool,
    ) -> GisInspectResponse:
        """
        Shared profiling and pagination helper for fallback in-memory GeoDataFrame/DataFrame loads.

        Params:
            df: Loaded GeoDataFrame or DataFrame
            file_name: Display filename
            file_format: Format string
            engine: Reader engine label
            page: 1-based page index
            page_size: Rows per page
            selected_columns: Optional display columns
            filters: Validated attribute filters
            include_profiles: Compute column profiles flag
            include_rows: Return paginated rows flag
        Returns:
            Validated GisInspectResponse instance
        Raises:
            DataValidationError: If columns or filters are invalid
        """
        total_rows = len(df)
        is_gdf = isinstance(df, gpd.GeoDataFrame) and "geometry" in df.columns
        geom_col = df.geometry.name if is_gdf else None
        geom_types = sorted({str(t) for t in df.geometry.geom_type.dropna().unique()}) if is_gdf else []
        geom_type = ", ".join(geom_types) if len(geom_types) > 0 else None
        crs_str = self._format_crs(df.crs) if is_gdf else None
        bbox_native = [float(v) for v in df.total_bounds] if (is_gdf and total_rows > 0) else None

        attr_df = df.drop(columns=[geom_col], errors="ignore") if geom_col else df
        fields = list(attr_df.columns)
        dtype_map = {col: str(attr_df[col].dtype) for col in fields}

        active_cols = self._resolve_selected_columns(fields, selected_columns, geom_col)
        self._validate_filter_columns(fields, filters)

        sample_df = attr_df.head(self._profile_sample_rows)
        sample_size = len(sample_df)
        is_sampled = total_rows > sample_size
        columns = (
            self._build_profiles_from_df(sample_df, fields, dtype_map, geom_col, geom_type)
            if include_profiles
            else self._build_schema_only_columns(fields, dtype_map, geom_col, geom_type)
        )

        filtered_df = apply_attribute_filters(attr_df, filters)
        filtered_rows = len(filtered_df)
        total_pages = max(1, int(math.ceil(filtered_rows / float(page_size))))
        safe_page = min(page, total_pages)
        offset = (safe_page - 1) * page_size
        page_rows = (
            self._dataframe_to_json_records(filtered_df[active_cols].iloc[offset : offset + page_size])
            if include_rows
            else []
        )

        extent = self._build_spatial_extent(crs_str=crs_str, bbox_native=bbox_native, has_geometry=is_gdf)
        return GisInspectResponse(
            file_name=file_name,
            file_format=file_format,
            engine=engine,
            crs=crs_str,
            geometry_column=geom_col,
            geometry_type=geom_type,
            has_geometry=is_gdf,
            total_rows=total_rows,
            filtered_rows=filtered_rows,
            page=safe_page,
            page_size=page_size,
            total_pages=total_pages,
            profile_sampled=is_sampled,
            profile_sample_size=sample_size,
            spatial_extent=extent,
            available_spatial_providers=self.list_spatial_providers(),
            columns=columns,
            selected_columns=active_cols,
            rows=page_rows,
        )

    # ------ CSV inspector (non-geometry filtered datasets) ------

    def _inspect_csv(
        self,
        path: Path,
        page: int,
        page_size: int,
        selected_columns: Optional[Sequence[str]],
        filters: List[AttributeFilterCondition],
        include_profiles: bool,
        include_rows: bool,
    ) -> GisInspectResponse:
        """
        Inspect a CSV dataset using chunked pandas reads and automatic delimiter detection.

        Params:
            path: Resolved .csv file Path
            page: 1-based page index
            page_size: Rows per page
            selected_columns: Optional display columns
            filters: Validated attribute filters
            include_profiles: Compute column profiles flag
            include_rows: Return paginated rows flag
        Returns:
            Validated GisInspectResponse instance
        Raises:
            DataLoadError: If CSV file cannot be read
            DataValidationError: If columns or filters are invalid
        """
        sep = self._detect_csv_delimiter(path)
        try:
            header_df = pd.read_csv(path, sep=sep, nrows=0)
        except Exception as exc:
            raise DataLoadError(f"Failed to read CSV header for '{path.name}': {exc}") from exc

        fields = list(header_df.columns)
        active_cols = self._resolve_selected_columns(fields, selected_columns, None)
        filter_cols = self._validate_filter_columns(fields, filters)

        with path.open("r", encoding="utf-8", errors="replace") as handle:
            total_rows = max(0, sum(1 for _ in handle) - 1)

        sample_df = pd.read_csv(path, sep=sep, nrows=self._profile_sample_rows) if total_rows > 0 else header_df
        dtype_map = {col: str(sample_df[col].dtype) for col in fields}
        sample_size = len(sample_df)
        is_sampled = total_rows > sample_size
        columns = (
            self._build_profiles_from_df(sample_df, fields, dtype_map, None, None)
            if include_profiles
            else self._build_schema_only_columns(fields, dtype_map, None, None)
        )

        filtered_rows = total_rows
        page_rows: List[Dict[str, Any]] = []
        if include_rows and total_rows > 0:
            offset = (page - 1) * page_size
            target_end = offset + page_size
            if len(filters) == 0:
                skip_range = range(1, offset + 1) if offset > 0 else None
                page_df = pd.read_csv(path, sep=sep, usecols=active_cols, skiprows=skip_range, nrows=page_size)
                page_rows = self._dataframe_to_json_records(page_df[active_cols])
            else:
                read_cols = list(dict.fromkeys(active_cols + filter_cols))
                matched_total = 0
                collected: List[pd.DataFrame] = []
                for chunk in pd.read_csv(path, sep=sep, usecols=read_cols, chunksize=self._stream_batch_size):
                    matched = apply_attribute_filters(chunk, filters)
                    n_match = len(matched)
                    if n_match == 0:
                        continue
                    b_start = matched_total
                    b_end = matched_total + n_match
                    if b_end > offset and b_start < target_end:
                        collected.append(matched[active_cols].iloc[max(0, offset - b_start) : min(n_match, target_end - b_start)])
                    matched_total = b_end
                filtered_rows = matched_total
                page_df = pd.concat(collected, ignore_index=True) if len(collected) > 0 else pd.DataFrame(columns=active_cols)
                page_rows = self._dataframe_to_json_records(page_df)
        elif not include_rows and len(filters) > 0 and total_rows > 0:
            filtered_rows = sum(
                len(apply_attribute_filters(chunk, filters))
                for chunk in pd.read_csv(path, sep=sep, usecols=filter_cols, chunksize=self._stream_batch_size)
            )

        total_pages = max(1, int(math.ceil(filtered_rows / float(page_size))))
        return GisInspectResponse(
            file_name=path.name,
            file_format="csv",
            engine="pandas_csv",
            crs=None,
            geometry_column=None,
            geometry_type=None,
            has_geometry=False,
            total_rows=total_rows,
            filtered_rows=filtered_rows,
            page=min(page, total_pages),
            page_size=page_size,
            total_pages=total_pages,
            profile_sampled=is_sampled,
            profile_sample_size=sample_size,
            spatial_extent=SpatialExtentModel(supports_map_preview=False),
            available_spatial_providers=self.list_spatial_providers(),
            columns=columns,
            selected_columns=active_cols,
            rows=page_rows,
        )

    @staticmethod
    def _detect_csv_delimiter(path: Path) -> str:
        """
        Detect whether a CSV file uses semicolon or comma delimiters from its header line.

        Params:
            path: CSV file Path
        Returns:
            Delimiter character (';' or ',')
        Raises:
            None
        """
        try:
            with path.open("r", encoding="utf-8", errors="replace") as handle:
                first_line = handle.readline()
            if first_line.count(";") >= first_line.count(",") and ";" in first_line:
                return ";"
            dialect = csv.Sniffer().sniff(first_line, delimiters=";,")
            return dialect.delimiter
        except Exception:
            return ";"

    # ------ profiling, CRS, spatial extent & JSON serialization helpers ------

    def _build_profiles_from_df(
        self,
        sample_df: pd.DataFrame,
        fields: Sequence[str],
        dtype_map: Dict[str, str],
        geom_col: Optional[str],
        geom_type: Optional[str],
    ) -> List[ColumnProfileModel]:
        """
        Build ColumnProfileModel entries for all attribute columns plus optional geometry column.

        Params:
            sample_df: Non-geometry DataFrame slice
            fields: Ordered attribute column names
            dtype_map: Mapping of column name to dtype label
            geom_col: Optional geometry column name
            geom_type: Optional geometry type string
        Returns:
            List of ColumnProfileModel instances
        Raises:
            None
        """
        profiles: List[ColumnProfileModel] = []
        for col in fields:
            series = sample_df[col] if col in sample_df.columns else pd.Series(dtype=object)
            profiles.append(self._profile_series(col, dtype_map.get(col, str(series.dtype)), series))

        if geom_col is not None:
            profiles.append(
                ColumnProfileModel(
                    name=geom_col,
                    dtype=f"geometry ({geom_type})" if geom_type else "geometry",
                    is_geometry=True,
                )
            )
        return profiles

    @staticmethod
    def _build_schema_only_columns(
        fields: Sequence[str],
        dtype_map: Dict[str, str],
        geom_col: Optional[str],
        geom_type: Optional[str],
    ) -> List[ColumnProfileModel]:
        """
        Build lightweight schema-only ColumnProfileModel list without computing statistics.

        Params:
            fields: Ordered attribute column names
            dtype_map: Mapping of column name to dtype label
            geom_col: Optional geometry column name
            geom_type: Optional geometry type label
        Returns:
            List of schema-only ColumnProfileModel instances
        Raises:
            None
        """
        cols = [
            ColumnProfileModel(name=col, dtype=dtype_map.get(col, "object"), is_geometry=False)
            for col in fields
        ]
        if geom_col is not None:
            cols.append(
                ColumnProfileModel(
                    name=geom_col,
                    dtype=f"geometry ({geom_type})" if geom_type else "geometry",
                    is_geometry=True,
                )
            )
        return cols

    @staticmethod
    def _profile_series(
        name: str,
        dtype_label: str,
        series: pd.Series,
        exact_null_count: Optional[int] = None,
        total_rows_for_exact_nulls: Optional[int] = None,
    ) -> ColumnProfileModel:
        """
        Compute null rate, distinct count, numeric min/max, and representative sample values for one Series.

        Params:
            name: Column name
            dtype_label: Human-readable column type string
            series: Sampled or full pandas Series
            exact_null_count: Optional exact file-wide null count from Parquet footer
            total_rows_for_exact_nulls: Optional total row count paired with exact_null_count
        Returns:
            Validated ColumnProfileModel instance
        Raises:
            None
        """
        n_sample = len(series)
        if exact_null_count is not None and total_rows_for_exact_nulls is not None and total_rows_for_exact_nulls > 0:
            null_cnt = int(exact_null_count)
            non_null_cnt = max(0, int(total_rows_for_exact_nulls) - null_cnt)
            null_rate = round((null_cnt / float(total_rows_for_exact_nulls)) * 100.0, 2)
        else:
            null_cnt = int(series.isna().sum())
            non_null_cnt = int(n_sample - null_cnt)
            null_rate = round((null_cnt / float(n_sample)) * 100.0, 2) if n_sample > 0 else 0.0

        valid = series.dropna()
        unique_cnt = 0
        samples: List[Any] = []
        min_val: Optional[Any] = None
        max_val: Optional[Any] = None

        if len(valid) > 0:
            try:
                unique_cnt = int(valid.nunique(dropna=True))
                top_vals = valid.value_counts().head(MAX_SAMPLE_VALUES).index.tolist()
                samples = [GisDatasetInspector._to_json_scalar(v) for v in top_vals]
            except Exception as exc:
                _log.warning(f"Could not compute unique samples for column '{name}': {exc}")

            if pd.api.types.is_numeric_dtype(valid) and not pd.api.types.is_bool_dtype(valid):
                try:
                    num = pd.to_numeric(valid, errors="coerce").dropna()
                    if len(num) > 0:
                        min_val = GisDatasetInspector._to_json_scalar(num.min())
                        max_val = GisDatasetInspector._to_json_scalar(num.max())
                except Exception as exc:
                    _log.warning(f"Could not compute min/max for numeric column '{name}': {exc}")

        return ColumnProfileModel(
            name=name,
            dtype=dtype_label,
            is_geometry=False,
            null_count=null_cnt,
            null_rate_pct=null_rate,
            non_null_count=non_null_cnt,
            unique_count=unique_cnt,
            min_val=min_val,
            max_val=max_val,
            sample_values=samples,
        )

    @staticmethod
    def _format_crs(raw_crs: Any) -> Optional[str]:
        """
        Normalize a pyproj/GeoPandas/GeoParquet CRS representation into a concise authority string.

        Params:
            raw_crs: CRS object, PROJJSON dict, WKT string, or authority code
        Returns:
            Concise CRS string (e.g., 'EPSG:25832') or None
        Raises:
            None
        """
        if raw_crs is None:
            return None
        try:
            from pyproj import CRS
            crs_obj = CRS.from_user_input(raw_crs)
            auth = crs_obj.to_authority()
            if auth is not None:
                return f"{auth[0]}:{auth[1]}"
            return crs_obj.name or str(crs_obj)
        except Exception:
            text = str(raw_crs).strip()
            return text if len(text) > 0 else None

    @staticmethod
    def _build_spatial_extent(
        crs_str: Optional[str],
        bbox_native: Optional[List[float]],
        has_geometry: bool,
    ) -> SpatialExtentModel:
        """
        Construct SpatialExtentModel with native and reprojected WGS84 bounds for future map views.

        Params:
            crs_str: Detected native CRS string or None
            bbox_native: Optional native [minx, miny, maxx, maxy] bounding box
            has_geometry: Whether the dataset includes a geometry column
        Returns:
            Validated SpatialExtentModel instance
        Raises:
            None
        """
        if not has_geometry or bbox_native is None or len(bbox_native) != 4:
            return SpatialExtentModel(crs=crs_str, supports_map_preview=False)

        if not all(math.isfinite(float(v)) for v in bbox_native):
            return SpatialExtentModel(crs=crs_str, supports_map_preview=False)

        clean_native = [round(float(v), 4) for v in bbox_native]
        bbox_wgs84: Optional[List[float]] = None
        center_wgs84: Optional[List[float]] = None

        try:
            if crs_str is None or crs_str.upper() == CRS_WGS84:
                bbox_wgs84 = [round(float(v), 6) for v in bbox_native]
            else:
                from pyproj import Transformer
                transformer = Transformer.from_crs(crs_str, CRS_WGS84, always_xy=True)
                bounds = transformer.transform_bounds(*bbox_native, densify_pts=8)
                if all(math.isfinite(float(v)) for v in bounds):
                    bbox_wgs84 = [round(float(v), 6) for v in bounds]

            if bbox_wgs84 is not None:
                center_wgs84 = [
                    round((bbox_wgs84[0] + bbox_wgs84[2]) / 2.0, 6),
                    round((bbox_wgs84[1] + bbox_wgs84[3]) / 2.0, 6),
                ]
        except Exception as exc:
            _log.warning(f"Could not transform spatial extent from {crs_str!r} to {CRS_WGS84}: {exc}")

        return SpatialExtentModel(
            crs=crs_str,
            bbox_native=clean_native,
            bbox_wgs84=bbox_wgs84,
            center_wgs84=center_wgs84,
            supports_map_preview=(bbox_wgs84 is not None),
        )

    @staticmethod
    def _to_json_scalar(value: Any) -> Any:
        """
        Convert NumPy/Pandas scalar types and non-finite floats into clean JSON-serializable values.

        Params:
            value: Arbitrary scalar value
        Returns:
            JSON-safe Python primitive (None for NaN/Inf/NA)
        Raises:
            None
        """
        if value is None:
            return None
        try:
            if pd.isna(value):
                return None
        except (TypeError, ValueError):
            pass

        if isinstance(value, (np.integer,)):
            return int(value)
        if isinstance(value, (np.floating, float)):
            fval = float(value)
            return None if not math.isfinite(fval) else round(fval, 6)
        if isinstance(value, (np.bool_, bool)):
            return bool(value)
        if isinstance(value, (pd.Timestamp,)):
            return value.isoformat()
        if isinstance(value, (bytes, bytearray)):
            return f"<{len(value)} bytes>"
        return value

    @classmethod
    def _dataframe_to_json_records(cls, df: pd.DataFrame) -> List[Dict[str, Any]]:
        """
        Serialize a pandas DataFrame page into a list of JSON-safe row dictionaries.

        Params:
            df: Paginated non-geometry pandas DataFrame
        Returns:
            List of row dictionaries with sanitized scalar values
        Raises:
            None
        """
        if df is None or len(df) == 0:
            return []

        records: List[Dict[str, Any]] = []
        cols = list(df.columns)
        for row in df.itertuples(index=False, name=None):
            records.append({col: cls._to_json_scalar(val) for col, val in zip(cols, row)})
        return records
