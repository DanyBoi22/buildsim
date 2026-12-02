"""
FastAPI routes for workspace data preparation, file uploads, GIS filtering,
GIS-to-DistrictGenerator preprocessing, statistical profiling, synthetic GIS
generation, and parametric user scenario building.
"""

from __future__ import annotations

import logging
import shutil
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from fastapi import APIRouter, File, Form, Request, UploadFile
from pydantic import BaseModel, ConfigDict, Field, model_validator

from src.core.constants import (
    CRS_WGS84,
    MINIMUM_GDF_COLUMNS,
    RESIDENTIAL_TABULA_ARCHETYPES,
    RETROFIT_LEVELS,
    WOHNGEBAEUDE_CODES,
)
from src.core.gis_loader import ALKISDataLoader, DataFilterConfig, DataValidationError
from src.evaluation.comparator import (
    filter_by_tabula_archetype,
    filter_valid_electricity,
    load_residential_with_electricity,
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

router = APIRouter(prefix="/api/pipelines", tags=["pipelines"])


# --- Request Contracts ---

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
        Validate output format and optional target_archetypes against shared constants.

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
    List all available raw, interim, profile, scenario, simulation, and evaluation files.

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
    Upload a raw GIS dataset, .env configuration, or pre-existing scenario CSV into the workspace.

    Params:
        request: Active FastAPI Request
        file: Uploaded multipart file
        target_bucket: Destination folder key ('raw', 'filtered_gis', or 'scenarios')
    Returns:
        Dictionary with saved file metadata ('name', 'rel_path', 'size_kb', 'target_bucket')
    Raises:
        NotImplementedError: If an .xml file is uploaded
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

    if suffix == ".xml":
        raise NotImplementedError(f"XML input files are not supported: {safe_name}")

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


@router.post("/gis/filter")
def filter_gis_dataset(request: Request, payload: GisFilterRequest) -> Dict[str, Any]:
    """
    Independently filter, classify, optionally trim, and save a GIS dataset into data/interim/filtered_gis/.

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

    # 1. Load residential buildings with optional electricity and solar attributes
    if payload.require_electricity:
        extra_cols: List[str] = []
        if payload.only_high_confidence:
            extra_cols.append(payload.elec_conf_col)
        loaded_gdf, initial_count = _load_with_optional_solar(
            source_file=source_file,
            elec_col=payload.elec_col,
            extra_cols=extra_cols,
            preserve_solar=payload.preserve_solar_column,
        )
        filtered_gdf = filter_valid_electricity(
            gdf=loaded_gdf,
            elec_col=payload.elec_col,
            elec_unit_to_kwh=payload.elec_unit_to_kwh,
            only_high_confidence=payload.only_high_confidence,
            elec_conf_col=payload.elec_conf_col,
        )
    else:
        opt_cols = ["solar_pvarea_value", "retrofit"] if payload.preserve_solar_column else ["retrofit"]
        loader = ALKISDataLoader(
            filter_config=DataFilterConfig(
                keep_columns=sorted(MINIMUM_GDF_COLUMNS),
                optional_columns=opt_cols,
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

    # 3. Optional trimming or random sampling for rapid testing
    if payload.limit_rows is not None and payload.limit_rows < len(filtered_gdf):
        if payload.random_sample:
            filtered_gdf = filtered_gdf.sample(n=payload.limit_rows, random_state=payload.seed).copy()
        else:
            filtered_gdf = filtered_gdf.head(payload.limit_rows).copy()
        filtered_gdf = filtered_gdf.reset_index(drop=True)

    # 4. Persist intermediate dataset into data/interim/filtered_gis/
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

def _load_with_optional_solar(
    source_file: Path,
    elec_col: str,
    extra_cols: List[str],
    preserve_solar: bool,
):
    """
    Load residential GIS records requiring electricity while preserving optional solar/retrofit columns.

    Params:
        source_file: Resolved path to GIS input file
        elec_col: Electricity column name
        extra_cols: Additional mandatory columns (e.g., confidence column)
        preserve_solar: Whether to retain solar_pvarea_value as optional column when available
    Returns:
        Tuple of (loaded_gdf, initial_row_count)
    Raises:
        DataLoadError: If GIS file cannot be read
        DataValidationError: If required columns are missing
    """
    if not preserve_solar:
        return load_residential_with_electricity(
            source=source_file,
            elec_col=elec_col,
            extra_columns=extra_cols if len(extra_cols) > 0 else None,
            allowed_function_codes=WOHNGEBAEUDE_CODES,
        )

    keep_cols = set(MINIMUM_GDF_COLUMNS) | {elec_col.strip()} | {c.strip() for c in extra_cols}
    loader = ALKISDataLoader(
        filter_config=DataFilterConfig(
            keep_columns=sorted(keep_cols),
            optional_columns=["solar_pvarea_value", "retrofit"],
            allowed_function_codes=set(WOHNGEBAEUDE_CODES),
            drop_incomplete_rows=True,
        )
    )
    gdf, _, initial_count = loader.load(source=source_file)
    return gdf, initial_count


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
