"""
FastAPI routes for workspace data preparation, file uploads, GIS dataset
inspection, GIS filtering, GIS-to-DistrictGenerator preprocessing, statistical
profiling, synthetic GIS generation, and parametric user scenario building.
"""

from __future__ import annotations

import logging
import shutil
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import geopandas as gpd
from fastapi import APIRouter, File, Form, Query, Request, UploadFile
from pydantic import BaseModel, ConfigDict, Field, model_validator

from src.core.constants import (
    CRS_WGS84,
    MINIMUM_GDF_COLUMNS,
    RESIDENTIAL_TABULA_ARCHETYPES,
    RETROFIT_LEVELS,
    WOHNGEBAEUDE_CODES,
)
from src.core.gis_inspector import (
    DEFAULT_PAGE_SIZE,
    MAX_PAGE_SIZE,
    AttributeFilterCondition,
    GisDatasetInspector,
    SpatialPreviewRequest,
    apply_attribute_filters,
)
from src.core.gis_loader import ALKISDataLoader, DataFilterConfig, DataValidationError
from src.evaluation.comparator import (
    filter_by_tabula_archetype,
    filter_valid_electricity,
    save_intermediate_data,
)
from src.pipelines.gis_preprocessing import GisPreprocessor, GisPreprocessorConfig
from src.pipelines.synthetic_gis import (
    DistrictProfilerPipeline,
    SyntheticGisConfig,
    SyntheticGisGenerator,
)
from src.pipelines.user_scenario import UserScenarioBuilder, UserScenarioRequest
from src.web.paths import (
    ALLOWED_UPLOAD_EXTENSIONS,
    ensure_data_directories,
    list_workspace_artifacts,
    resolve_safe_data_path,
    sanitize_filename,
)

# Configure module-level logger
_log = logging.getLogger(__name__)

# Shared inspector instance (allows registering Tier 3 spatial preview plugins at startup)
_GIS_INSPECTOR = GisDatasetInspector()

router = APIRouter(prefix="/api/pipelines", tags=["pipelines"])


def get_gis_inspector() -> GisDatasetInspector:
    """
    Return the shared GisDatasetInspector instance used by web routes.

    Params:
        None
    Returns:
        Shared GisDatasetInspector instance
    Raises:
        None
    """
    return _GIS_INSPECTOR


# --- Request Contracts ---

class GisInspectRequest(BaseModel):
    """Pydantic request contract for Tier 2 GIS dataset inspection and pagination."""

    model_config = ConfigDict(extra="forbid")

    source_path: str = Field(..., min_length=1, description="Relative path to source GIS, XML, or CSV file under data/")
    page: int = Field(default=1, ge=1, description="1-based page index")
    page_size: int = Field(default=DEFAULT_PAGE_SIZE, ge=1, le=MAX_PAGE_SIZE, description="Rows per page")
    selected_columns: Optional[List[str]] = Field(
        default=None,
        description="Optional list of non-geometry columns to include in the returned page",
    )  # Selected display columns
    attribute_filters: Optional[List[AttributeFilterCondition]] = Field(
        default=None,
        description="Optional server-side attribute filter conditions",
    )  # Tier 2 filter rules
    include_profiles: bool = Field(
        default=True,
        description="Compute per-column null rates, unique counts, numeric bounds, and sample values",
    )  # Column profile flag
    include_rows: bool = Field(
        default=True,
        description="Return paginated tabular preview rows",
    )  # Table rows flag


class GisFilterRequest(BaseModel):
    """Pydantic request contract for filtering/trimming raw or interim GIS data into data/interim/filtered_gis/."""

    model_config = ConfigDict(extra="forbid")

    source_path: str = Field(..., min_length=1, description="Relative path to source GIS file under data/")
    output_name: str = Field(..., min_length=1, description="Destination filename stem (saved to filtered_gis)")
    output_format: str = Field(default="parquet", description="Output format: 'parquet', 'geojson', 'gpkg', or 'csv'")
    require_electricity: bool = Field(default=True, description="Filter to positive real electricity records")
    elec_col: str = Field(default="elec_value", description="Electricity column name in source GIS dataset")
    elec_unit_to_kwh: float = Field(default=1.0, gt=0.0, description="Multiplier converting elec_col to kWh/year")
    only_high_confidence: bool = Field(default=False, description="Keep only elec_high_confidence == True")
    elec_conf_col: str = Field(default="elec_high_confidence", description="Electricity confidence column name")
    preserve_solar_column: bool = Field(
        default=True,
        description="Retain solar_pvarea_value as optional column when present",
    )  # Keep optional PV area
    target_archetypes: Optional[List[str]] = Field(
        default=None,
        description="Optional list of TABULA residential archetypes to keep (e.g., ['MFH'])",
    )  # Target archetypes filter
    attribute_filters: Optional[List[AttributeFilterCondition]] = Field(
        default=None,
        description="Optional custom Tier 2 server-side attribute filter rules",
    )  # Custom attribute filters
    selected_columns: Optional[List[str]] = Field(
        default=None,
        description="Optional subset of columns to retain in the exported filtered dataset",
    )  # Custom output column projection
    limit_rows: Optional[int] = Field(
        default=None,
        ge=1,
        description="Optional maximum number of buildings to retain for quick test datasets",
    )  # Optional trim count
    random_sample: bool = Field(default=False, description="Sample randomly when limit_rows is set")
    seed: int = Field(default=42, description="Random seed used when random_sample is True")

    @model_validator(mode="after")
    def _validate_request(self) -> "GisFilterRequest":
        """
        Validate output format, optional target_archetypes, and optional selected_columns.

        Params:
            None
        Returns:
            Validated GisFilterRequest instance
        Raises:
            ValueError: If output_format or target_archetypes are unsupported
        """
        clean_fmt = self.output_format.strip().lower().lstrip(".")
        if clean_fmt not in {"parquet", "geojson", "gpkg", "csv"}:
            raise ValueError("output_format must be one of 'parquet', 'geojson', 'gpkg', or 'csv'.")
        object.__setattr__(self, "output_format", clean_fmt)

        if self.target_archetypes is not None and len(self.target_archetypes) > 0:
            cleaned = [a.strip().upper() for a in self.target_archetypes if a.strip()]
            invalid = set(cleaned) - RESIDENTIAL_TABULA_ARCHETYPES
            if len(invalid) > 0:
                raise ValueError(
                    f"Unsupported target_archetypes {sorted(invalid)}. "
                    f"Allowed: {sorted(RESIDENTIAL_TABULA_ARCHETYPES)}."
                )
            object.__setattr__(self, "target_archetypes", cleaned)

        if self.selected_columns is not None:
            cleaned_cols = [c.strip() for c in self.selected_columns if isinstance(c, str) and len(c.strip()) > 0]
            object.__setattr__(self, "selected_columns", cleaned_cols if len(cleaned_cols) > 0 else None)

        return self


class GisPreprocessRequest(BaseModel):
    """Pydantic request contract for invoking GisPreprocessor.create_scenario."""

    model_config = ConfigDict(extra="forbid")

    source_path: str = Field(..., min_length=1, description="Relative path to GIS dataset under data/")
    scenario_name: Optional[str] = Field(
        default=None,
        description="Optional scenario stem (defaults to '{input_stem}_dg')",
    )  # Optional output stem
    retrofit: int = Field(default=0, description="Default TABULA retrofit level (0, 1, or 2)")
    pv_field: str = Field(default="solar_pvarea_value", description="Optional GIS total PV area column [m2]")
    pv_side1_field: Optional[str] = Field(default=None, description="Optional PV side 1 column [m2]")
    pv_side2_field: Optional[str] = Field(default=None, description="Optional PV side 2 column [m2]")
    gamma_field: Optional[str] = Field(default=None, description="Optional PV azimuth column [deg]")
    heater: str = Field(default="HP", min_length=1, description="Space heating system identifier")
    dhw_heater: str = Field(default="EH_DHW", min_length=1, description="Domestic hot water heater identifier")

    @model_validator(mode="after")
    def _validate_retrofit(self) -> "GisPreprocessRequest":
        """
        Validate default retrofit level against src.core.constants.RETROFIT_LEVELS.

        Params:
            None
        Returns:
            Validated GisPreprocessRequest instance
        Raises:
            ValueError: If retrofit is not in RETROFIT_LEVELS
        """
        if self.retrofit not in set(RETROFIT_LEVELS):
            raise ValueError(f"retrofit must be one of {sorted(RETROFIT_LEVELS)}.")
        return self


class DistrictProfileRequest(BaseModel):
    """Pydantic request contract for running DistrictProfilerPipeline on a workspace GIS file."""

    model_config = ConfigDict(extra="forbid")

    source_path: str = Field(..., min_length=1, description="Relative path to GIS dataset under data/")
    district_name: str = Field(..., min_length=1, description="District profile identifier")
    border_polygon: Optional[List[List[float]]] = Field(
        default=None,
        description="Optional list of [lon, lat] or [x, y] pairs defining a spatial clip boundary",
    )  # Optional spatial clip polygon
    border_crs: str = Field(default=CRS_WGS84, min_length=1, description="CRS string of border_polygon")


class SyntheticGenerateRequest(BaseModel):
    """Pydantic request contract for generating synthetic ALKIS GIS data and optional scenario CSV."""

    model_config = ConfigDict(extra="forbid")

    profile_path: str = Field(..., min_length=1, description="Relative path to profile JSON under data/")
    district_name: str = Field(..., min_length=1, description="Synthetic district identifier stem")
    n_buildings: int = Field(default=50, ge=1, le=50000, description="Number of synthetic buildings to sample")
    seed: Optional[int] = Field(default=42, description="Optional integer random seed")
    only_dg_supported: bool = Field(default=True, description="Restrict to TABULA_FACTORS supported types/years")
    default_retrofit: int = Field(default=0, description="Default TABULA retrofit level (0, 1, or 2)")
    include_solar_defaults: bool = Field(default=False, description="Populate default solar_pvarea_value")
    also_create_scenario: bool = Field(
        default=True,
        description="If True, immediately chain synthetic GeoParquet through GisPreprocessor",
    )  # Chain into scenario CSV


# ------------------ Route Endpoints ------------------

@router.get("/artifacts")
def get_workspace_artifacts(request: Request) -> Dict[str, Any]:
    """
    List all available raw, interim, inspectable, profile, scenario, simulation, and evaluation files.

    Params:
        request: Active FastAPI Request providing app.state.project_root
    Returns:
        Dictionary of discovered workspace artifacts by logical category
    Raises:
        DataValidationError: If project root configuration is invalid
    """
    project_root: Path = request.app.state.project_root
    return list_workspace_artifacts(project_root)


@router.post("/upload")
def upload_workspace_file(
    request: Request,
    file: UploadFile = File(...),
    target_bucket: str = Form("raw"),
) -> Dict[str, Any]:
    """
    Upload a raw GIS/XML dataset, .env configuration, or pre-existing scenario CSV into the workspace.

    Params:
        request: Active FastAPI Request
        file: Uploaded multipart file
        target_bucket: Destination folder key ('raw', 'filtered_gis', or 'scenarios')
    Returns:
        Dictionary with saved file metadata ('name', 'rel_path', 'size_kb', 'target_bucket')
    Raises:
        DataValidationError: If target_bucket, filename, or extension is unsupported
    """
    allowed_buckets = {"raw", "filtered_gis", "scenarios"}
    clean_bucket = target_bucket.strip().lower()
    if clean_bucket not in allowed_buckets:
        raise DataValidationError(f"target_bucket must be one of {sorted(allowed_buckets)}.")

    if file is None or file.filename is None or len(file.filename.strip()) == 0:
        raise DataValidationError("Uploaded file must include a non-empty filename.")

    safe_name = sanitize_filename(file.filename)
    suffix = Path(safe_name).suffix.lower()

    is_env_file = suffix == ".env" or safe_name.startswith(".env")
    if not is_env_file and suffix not in ALLOWED_UPLOAD_EXTENSIONS:
        raise DataValidationError(
            f"Unsupported file extension {suffix!r}. Allowed: {sorted(ALLOWED_UPLOAD_EXTENSIONS)}."
        )

    project_root: Path = request.app.state.project_root
    dirs = ensure_data_directories(project_root)
    destination = dirs[clean_bucket] / safe_name

    # Stream uploaded bytes safely to disk
    try:
        with destination.open("wb") as handle:
            shutil.copyfileobj(file.file, handle)
    finally:
        file.file.close()

    _log.info(f"Uploaded workspace file to {destination}")
    return {
        "name": destination.name,
        "rel_path": destination.relative_to(project_root).as_posix(),
        "size_kb": round(destination.stat().st_size / 1024.0, 2),
        "target_bucket": clean_bucket,
    }


@router.get("/gis/schema")
def inspect_gis_schema(
    request: Request,
    source_path: str = Query(..., min_length=1, description="Relative path to GIS/XML/CSV file under data/"),
    include_profiles: bool = Query(default=True, description="Include per-column null/unique/sample profiles"),
) -> Dict[str, Any]:
    """
    Return fast metadata, spatial extent, and optional Tier 2 column profiles without loading table rows.

    Params:
        request: Active FastAPI Request
        source_path: Relative path to GIS, XML, or CSV file under data/
        include_profiles: Whether to compute column null rates, unique counts, and samples
    Returns:
        Serialized GisInspectResponse dictionary with empty rows
    Raises:
        FileNotFoundError: If source_path does not exist
        DataValidationError: If source_path escapes data/ or has an unsupported extension
    """
    project_root: Path = request.app.state.project_root
    source_file = resolve_safe_data_path(project_root, source_path, must_exist=True)
    result = _GIS_INSPECTOR.inspect_dataset(
        source_path=source_file,
        page=1,
        page_size=1,
        include_profiles=include_profiles,
        include_rows=False,
    )
    return result.model_dump(mode="json")


@router.post("/gis/inspect")
def inspect_gis_dataset(request: Request, payload: GisInspectRequest) -> Dict[str, Any]:
    """
    Inspect schema, Tier 2 column profiles, spatial extent, and paginated filtered rows for a GIS dataset.

    Params:
        request: Active FastAPI Request
        payload: Validated GisInspectRequest specifying pagination, columns, and filters
    Returns:
        Serialized GisInspectResponse dictionary
    Raises:
        FileNotFoundError: If source_path does not exist
        DataValidationError: If pagination, columns, or attribute filters are invalid
    """
    project_root: Path = request.app.state.project_root
    source_file = resolve_safe_data_path(project_root, payload.source_path, must_exist=True)
    result = _GIS_INSPECTOR.inspect_dataset(
        source_path=source_file,
        page=payload.page,
        page_size=payload.page_size,
        selected_columns=payload.selected_columns,
        filters=payload.attribute_filters,
        include_profiles=payload.include_profiles,
        include_rows=payload.include_rows,
    )
    return result.model_dump(mode="json")


@router.post("/gis/spatial-preview")
def preview_gis_spatial(request: Request, payload: SpatialPreviewRequest) -> Dict[str, Any]:
    """
    Extensible Tier 3 spatial map preview endpoint delegating to registered BaseSpatialPreviewProvider plugins.

    Params:
        request: Active FastAPI Request
        payload: Validated SpatialPreviewRequest with optional viewport bbox and attribute filters
    Returns:
        Provider-specific spatial preview payload dictionary
    Raises:
        FileNotFoundError: If source_path does not exist
        NotImplementedError: If no Tier 3 spatial preview provider is registered yet (HTTP 501)
        DataValidationError: If source_path or provider configuration is invalid
    """
    project_root: Path = request.app.state.project_root
    source_file = resolve_safe_data_path(project_root, payload.source_path, must_exist=True)
    return _GIS_INSPECTOR.render_spatial_preview(source_path=source_file, request=payload)


@router.post("/gis/filter")
def filter_gis_dataset(request: Request, payload: GisFilterRequest) -> Dict[str, Any]:
    """
    Independently filter, classify, apply custom attribute filters, project columns, and save a GIS dataset.

    Params:
        request: Active FastAPI Request
        payload: Validated GisFilterRequest specifying filtering and export parameters
    Returns:
        Dictionary containing row counts, saved artifact path, and up to 15 preview rows
    Raises:
        FileNotFoundError: If source_path does not exist
        DataValidationError: If filtering parameters or resulting dataset are invalid
    """
    project_root: Path = request.app.state.project_root
    dirs = ensure_data_directories(project_root)
    source_file = resolve_safe_data_path(project_root, payload.source_path, must_exist=True)

    extra_optional = _collect_optional_filter_columns(payload)

    # 1. Load residential buildings with optional electricity and extra attribute columns
    if payload.require_electricity:
        extra_required = [payload.elec_conf_col] if payload.only_high_confidence else []
        loaded_gdf, initial_count = _load_residential_with_extras(
            source_file=source_file,
            elec_col=payload.elec_col,
            extra_required=extra_required,
            extra_optional=extra_optional,
        )
        filtered_gdf = filter_valid_electricity(
            gdf=loaded_gdf,
            elec_col=payload.elec_col,
            elec_unit_to_kwh=payload.elec_unit_to_kwh,
            only_high_confidence=payload.only_high_confidence,
            elec_conf_col=payload.elec_conf_col,
        )
    else:
        loader = ALKISDataLoader(
            filter_config=DataFilterConfig(
                keep_columns=sorted(MINIMUM_GDF_COLUMNS),
                optional_columns=extra_optional,
                allowed_function_codes=set(WOHNGEBAEUDE_CODES),
                drop_incomplete_rows=True,
            )
        )
        filtered_gdf, _, initial_count = loader.load(source=source_file)

    residential_count = len(filtered_gdf)

    # 2. Optional TABULA archetype filtering
    if payload.target_archetypes is not None and len(payload.target_archetypes) > 0:
        filtered_gdf = filter_by_tabula_archetype(
            gdf=filtered_gdf,
            target_archetypes=payload.target_archetypes,
        )

    archetype_count = len(filtered_gdf)

    # 3. Optional Tier 2 custom attribute filtering
    if payload.attribute_filters is not None and len(payload.attribute_filters) > 0:
        filtered_gdf = apply_attribute_filters(filtered_gdf, payload.attribute_filters)
        if len(filtered_gdf) == 0:
            raise DataValidationError("No buildings remained after applying custom attribute filters.")
        filtered_gdf = filtered_gdf.reset_index(drop=True)

    attribute_count = len(filtered_gdf)

    # 4. Optional trimming or random sampling for rapid testing
    if payload.limit_rows is not None and payload.limit_rows < len(filtered_gdf):
        if payload.random_sample:
            filtered_gdf = filtered_gdf.sample(n=payload.limit_rows, random_state=payload.seed).copy()
        else:
            filtered_gdf = filtered_gdf.head(payload.limit_rows).copy()
        filtered_gdf = filtered_gdf.reset_index(drop=True)

    # 5. Optional custom column projection (always preserving geometry for geospatial output formats)
    if payload.selected_columns is not None and len(payload.selected_columns) > 0:
        filtered_gdf = _project_export_columns(
            gdf=filtered_gdf,
            selected_columns=payload.selected_columns,
            output_format=payload.output_format,
            require_electricity=payload.require_electricity,
            elec_col=payload.elec_col,
        )

    # 6. Persist intermediate dataset into data/interim/filtered_gis/
    safe_stem = sanitize_filename(Path(payload.output_name).stem)
    out_path = dirs["filtered_gis"] / f"{safe_stem}.{payload.output_format}"
    written = save_intermediate_data(filtered_gdf, out_path)

    preview_df = filtered_gdf.drop(columns=["geometry"], errors="ignore").head(15)
    preview_records = _dataframe_to_clean_records(preview_df)

    return {
        "saved_path": written.relative_to(project_root).as_posix(),
        "initial_rows": int(initial_count),
        "residential_valid_rows": int(residential_count),
        "archetype_filtered_rows": int(archetype_count),
        "attribute_filtered_rows": int(attribute_count),
        "final_rows": int(len(filtered_gdf)),
        "columns": list(preview_df.columns),
        "preview": preview_records,
    }


@router.post("/gis/preprocess")
def preprocess_gis_to_scenario(request: Request, payload: GisPreprocessRequest) -> Dict[str, Any]:
    """
    Run GisPreprocessor on a raw or interim GIS dataset and write the scenario CSV to data/interim/scenarios/.

    Params:
        request: Active FastAPI Request
        payload: Validated GisPreprocessRequest
    Returns:
        Serialized ScenarioArtifactContract with relative workspace paths
    Raises:
        FileNotFoundError: If source_path does not exist
        DataValidationError: If GIS classification or TABULA geometry calibration fails
    """
    project_root: Path = request.app.state.project_root
    dirs = ensure_data_directories(project_root)
    source_file = resolve_safe_data_path(project_root, payload.source_path, must_exist=True)

    stem = (
        sanitize_filename(Path(payload.scenario_name).stem)
        if payload.scenario_name is not None and len(payload.scenario_name.strip()) > 0
        else f"{source_file.stem}_dg"
    )
    output_csv = dirs["scenarios"] / f"{stem}.csv"

    config = GisPreprocessorConfig(
        pv_field=payload.pv_field,
        pv_side1_field=payload.pv_side1_field,
        pv_side2_field=payload.pv_side2_field,
        gamma_field=payload.gamma_field,
        retrofit=payload.retrofit,
        heater=payload.heater,
        dhw_heater=payload.dhw_heater,
    )
    artifact = GisPreprocessor(config=config).create_scenario(
        input_path=source_file,
        output_scenario=output_csv,
        source_origin="gis_preprocessing",
    )
    return _serialize_artifact(artifact, project_root)


@router.post("/synthetic/profile")
def run_district_profiler(request: Request, payload: DistrictProfileRequest) -> Dict[str, Any]:
    """
    Profile an ALKIS GIS dataset into a validated DistrictProfileOutput JSON in data/interim/profiles/.

    Params:
        request: Active FastAPI Request
        payload: Validated DistrictProfileRequest
    Returns:
        Dictionary with saved profile relative path and full DistrictProfileOutput payload
    Raises:
        FileNotFoundError: If source_path does not exist
        DataValidationError: If profiling or border polygon validation fails
    """
    project_root: Path = request.app.state.project_root
    dirs = ensure_data_directories(project_root)
    source_file = resolve_safe_data_path(project_root, payload.source_path, must_exist=True)

    border_coords: Optional[List[Tuple[float, float]]] = None
    if payload.border_polygon is not None and len(payload.border_polygon) > 0:
        border_coords = [(float(pt[0]), float(pt[1])) for pt in payload.border_polygon]

    safe_name = sanitize_filename(payload.district_name.strip().lower().replace(" ", "_"))
    out_json = dirs["profiles"] / f"{safe_name}_profile.json"

    pipeline = DistrictProfilerPipeline.create_default_pipeline()
    profile = pipeline.run(
        source=source_file,
        district_name=payload.district_name.strip(),
        border_polygon=border_coords,
        border_crs=payload.border_crs,
        output_path=out_json,
    )
    return {
        "profile_path": out_json.relative_to(project_root).as_posix(),
        "profile": profile.model_dump(mode="json"),
    }


@router.post("/synthetic/generate")
def generate_synthetic_district(request: Request, payload: SyntheticGenerateRequest) -> Dict[str, Any]:
    """
    Sample a synthetic ALKIS GeoParquet from a saved DistrictProfileOutput and optionally create a scenario CSV.

    Params:
        request: Active FastAPI Request
        payload: Validated SyntheticGenerateRequest
    Returns:
        Dictionary with synthetic GeoParquet path, building count, and optional ScenarioArtifactContract
    Raises:
        FileNotFoundError: If profile_path does not exist
        DataValidationError: If synthetic generation or scenario preprocessing fails
    """
    project_root: Path = request.app.state.project_root
    dirs = ensure_data_directories(project_root)
    profile_file = resolve_safe_data_path(project_root, payload.profile_path, must_exist=True)

    safe_stem = sanitize_filename(payload.district_name.strip().lower().replace(" ", "_"))
    out_parquet = dirs["filtered_gis"] / f"{safe_stem}_synthetic.parquet"

    syn_cfg = SyntheticGisConfig(
        n_buildings=payload.n_buildings,
        district_name=safe_stem,
        seed=payload.seed,
        only_dg_supported=payload.only_dg_supported,
        default_retrofit=payload.default_retrofit,
        include_solar_defaults=payload.include_solar_defaults,
    )
    generator = SyntheticGisGenerator(config=syn_cfg)

    if payload.also_create_scenario:
        out_csv = dirs["scenarios"] / f"{safe_stem}_dg.csv"
        artifact = generator.generate_scenario(
            profile=profile_file,
            output_scenario=out_csv,
            output_parquet=out_parquet,
        )
        return {
            "parquet_path": out_parquet.relative_to(project_root).as_posix(),
            "building_count": artifact.building_count,
            "scenario_artifact": _serialize_artifact(artifact, project_root),
        }

    gdf = generator.generate_geodataframe(profile=profile_file, output_parquet=out_parquet)
    return {
        "parquet_path": out_parquet.relative_to(project_root).as_posix(),
        "building_count": int(len(gdf)),
        "scenario_artifact": None,
    }


@router.post("/user-scenario/build")
def build_user_scenario(request: Request, payload: UserScenarioRequest) -> Dict[str, Any]:
    """
    Generate a parametric DistrictGenerator scenario CSV directly from BuildingGroupSpec definitions.

    Params:
        request: Active FastAPI Request
        payload: Validated UserScenarioRequest
    Returns:
        Serialized ScenarioArtifactContract with relative workspace paths
    Raises:
        DataValidationError: If any BuildingGroupSpec or PV area check fails
    """
    project_root: Path = request.app.state.project_root
    dirs = ensure_data_directories(project_root)

    builder = UserScenarioBuilder(output_dir=dirs["scenarios"])
    artifact = builder.create_scenario(payload)
    return _serialize_artifact(artifact, project_root)


# ------------------ Helper Functions ------------------

def _collect_optional_filter_columns(payload: GisFilterRequest) -> List[str]:
    """
    Gather optional columns needed by solar preservation, attribute filters, and custom column selection.

    Params:
        payload: Validated GisFilterRequest
    Returns:
        Deduplicated list of optional column names
    Raises:
        None
    """
    cols: List[str] = ["retrofit"]
    if payload.preserve_solar_column:
        cols.append("solar_pvarea_value")
    if payload.attribute_filters:
        for cond in payload.attribute_filters:
            if cond.column not in cols and cond.column != "geometry":
                cols.append(cond.column)
    if payload.selected_columns:
        for col in payload.selected_columns:
            if col not in cols and col != "geometry":
                cols.append(col)
    return cols


def _load_residential_with_extras(
    source_file: Path,
    elec_col: str,
    extra_required: List[str],
    extra_optional: List[str],
) -> Tuple[gpd.GeoDataFrame, int]:
    """
    Load residential GIS records requiring electricity while preserving optional filter/projection columns.

    Params:
        source_file: Resolved path to GIS input file
        elec_col: Mandatory electricity column name
        extra_required: Additional mandatory columns (e.g., confidence flag)
        extra_optional: Optional attribute columns preserved when present
    Returns:
        Tuple of (loaded_gdf, initial_row_count)
    Raises:
        DataLoadError: If GIS file cannot be read
        DataValidationError: If required columns are missing
    """
    keep_cols = set(MINIMUM_GDF_COLUMNS) | {elec_col.strip()} | {c.strip() for c in extra_required}
    opt_cols = [c for c in extra_optional if c not in keep_cols]
    loader = ALKISDataLoader(
        filter_config=DataFilterConfig(
            keep_columns=sorted(keep_cols),
            optional_columns=opt_cols,
            allowed_function_codes=set(WOHNGEBAEUDE_CODES),
            drop_incomplete_rows=True,
        )
    )
    gdf, _, initial_count = loader.load(source=source_file)
    return gdf, initial_count


def _project_export_columns(
    gdf: gpd.GeoDataFrame,
    selected_columns: List[str],
    output_format: str,
    require_electricity: bool,
    elec_col: str,
) -> gpd.GeoDataFrame:
    """
    Project filtered GeoDataFrame to user-selected columns while preserving geometry for spatial formats.

    Params:
        gdf: Filtered GeoDataFrame
        selected_columns: Ordered list of user-selected columns from the inspector
        output_format: Target export format ('parquet', 'geojson', 'gpkg', or 'csv')
        require_electricity: Whether normalized 'real_elec_kwh' was generated
        elec_col: Source electricity column name
    Returns:
        Projected GeoDataFrame (or DataFrame slice wrapped as GeoDataFrame when geometry retained)
    Raises:
        DataValidationError: If none of the selected columns exist in the filtered dataset
    """
    available = set(gdf.columns)
    keep: List[str] = [col for col in selected_columns if col in available and col != "geometry"]

    if require_electricity and "real_elec_kwh" in available and "real_elec_kwh" not in keep:
        if elec_col in keep:
            keep.append("real_elec_kwh")

    if len(keep) == 0:
        raise DataValidationError("None of the selected_columns exist in the filtered dataset.")

    if output_format != "csv" and "geometry" in available:
        keep.append("geometry")
        return gpd.GeoDataFrame(gdf[keep].copy(), geometry="geometry", crs=gdf.crs)

    return gdf[keep].copy()


def _serialize_artifact(artifact: Any, project_root: Path) -> Dict[str, Any]:
    """
    Serialize ScenarioArtifactContract with portable relative workspace paths.

    Params:
        artifact: ScenarioArtifactContract instance
        project_root: Resolved project root Path
    Returns:
        JSON-serializable dictionary
    Raises:
        None
    """
    scen_rel = artifact.scenario_csv_path.resolve().relative_to(project_root.resolve()).as_posix()
    rep_rel = (
        artifact.report_csv_path.resolve().relative_to(project_root.resolve()).as_posix()
        if artifact.report_csv_path is not None
        else None
    )
    return {
        "scenario_name": artifact.scenario_name,
        "scenario_csv_path": scen_rel,
        "report_csv_path": rep_rel,
        "source_origin": artifact.source_origin,
        "building_count": artifact.building_count,
    }


def _dataframe_to_clean_records(df) -> List[Dict[str, Any]]:
    """
    Convert a pandas DataFrame slice into JSON-safe records replacing NaN/NA with None.

    Params:
        df: pandas DataFrame
    Returns:
        List of JSON-serializable row dictionaries
    Raises:
        None
    """
    clean_df = df.astype(object).where(df.notna(), None)
    return clean_df.to_dict(orient="records")
