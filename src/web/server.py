"""
FastAPI application factory and local web server entry point for the
District Profile Platform.

Enforces headless Matplotlib ('Agg'), mounts static assets and Jinja2 templates,
maps domain exceptions to clean HTTP status codes, and registers all API routers.
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any, Dict, Optional

import matplotlib

# Force non-interactive headless backend before any pyplot import in web worker threads
matplotlib.use("Agg")

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from src.core.constants import (
    RESIDENTIAL_TABULA_ARCHETYPES,
    RETROFIT_LABELS,
    RETROFIT_LEVELS,
    TABULA_CLASSES,
)
from src.core.gis_loader import DataLoadError, DataValidationError
from src.evaluation.plots import PLOT_REGISTRY
from src.pipelines.gis_preprocessing import DG_TYPES
from src.web.jobs import SimulationJobManager
from src.web.paths import ensure_data_directories, resolve_project_root
from src.web.routes import pipelines_router, results_router, simulation_router

# Configure root logging
logging.basicConfig(level=logging.INFO, format="%(levelname)s | %(name)s | %(message)s")
_log = logging.getLogger(__name__)

# Web asset directories relative to this module
_WEB_DIR = Path(__file__).resolve().parent
_STATIC_DIR = _WEB_DIR / "static"
_TEMPLATES_DIR = _WEB_DIR / "templates"


# ------------------ Public Functions ------------------

def create_app(
    project_root: Optional[Path] = None,
    max_sim_workers: int = 2,
) -> FastAPI:
    """
    Create and configure the FastAPI application instance with routes, templates, and error handlers.

    Params:
        project_root: Optional repository root override (defaults to parent of src/)
        max_sim_workers: Maximum concurrent background DistrictGenerator workers
    Returns:
        Configured FastAPI application instance
    Raises:
        DataValidationError: If project_root or max_sim_workers are invalid
    """
    resolved_root = resolve_project_root(project_root)
    ensure_data_directories(resolved_root)

    app = FastAPI(
        title="District Profile Platform",
        version="0.1.0",
        description=(
            "Local web workbench for ALKIS GIS data preparation, DistrictGenerator preprocessing, "
            "synthetic district generation, parametric scenario building, simulation, and evaluation."
        ),
    )

    # Attach shared state cleanly to app.state
    app.state.project_root = resolved_root
    app.state.job_manager = SimulationJobManager(max_workers=max_sim_workers)

    # Mount static CSS/JS files and configure Jinja2 HTML templates
    app.mount("/static", StaticFiles(directory=str(_STATIC_DIR)), name="static")
    templates = Jinja2Templates(directory=str(_TEMPLATES_DIR))

    # Register domain exception handlers
    _register_exception_handlers(app)

    # Register API routers
    app.include_router(pipelines_router)
    app.include_router(simulation_router)
    app.include_router(results_router)

    @app.get("/", response_class=HTMLResponse)
    def render_dashboard(request: Request) -> HTMLResponse:
        """
        Render the lightweight single-page HTML dashboard with centralized constants injected.

        Params:
            request: Active FastAPI Request
        Returns:
            Rendered HTMLResponse
        Raises:
            None
        """
        context: Dict[str, Any] = {
            "dg_types": sorted(DG_TYPES),
            "residential_archetypes": sorted(RESIDENTIAL_TABULA_ARCHETYPES),
            "retrofit_levels": [
                {"code": lvl, "label": RETROFIT_LABELS[lvl]["name_en"]}
                for lvl in RETROFIT_LEVELS
            ],
            "tabula_epochs": [
                {"code": code, "era": meta["era"], "year": meta["year"]}
                for code, meta in TABULA_CLASSES.items()
            ],
            "plot_types": sorted(list(PLOT_REGISTRY.keys()) + ["diagnostics"]),
        }
        # Pass request explicitly for Starlette 1.0+ compatibility
        return templates.TemplateResponse(
            request=request,
            name="index.html",
            context=context,
        )

    @app.get("/api/health")
    def health_check(request: Request) -> Dict[str, Any]:
        """
        Return server liveness status and active workspace root path.

        Params:
            request: Active FastAPI Request
        Returns:
            Health status JSON dictionary
        Raises:
            None
        """
        return {
            "status": "ok",
            "project_root": str(request.app.state.project_root),
        }

    return app


# ------------------ Helper Functions ------------------

def _register_exception_handlers(app: FastAPI) -> None:
    """
    Map domain exceptions from src.core and standard library to structured JSON HTTP responses.

    Params:
        app: FastAPI application instance
    Returns:
        None
    Raises:
        None
    """
    @app.exception_handler(DataValidationError)
    async def handle_validation_error(_request: Request, exc: DataValidationError) -> JSONResponse:
        return JSONResponse(status_code=400, content={"detail": str(exc)})

    @app.exception_handler(ValueError)
    async def handle_value_error(_request: Request, exc: ValueError) -> JSONResponse:
        return JSONResponse(status_code=400, content={"detail": str(exc)})

    @app.exception_handler(FileNotFoundError)
    async def handle_not_found(_request: Request, exc: FileNotFoundError) -> JSONResponse:
        return JSONResponse(status_code=404, content={"detail": str(exc)})

    @app.exception_handler(NotImplementedError)
    async def handle_not_implemented(_request: Request, exc: NotImplementedError) -> JSONResponse:
        return JSONResponse(status_code=501, content={"detail": str(exc)})

    @app.exception_handler(DataLoadError)
    async def handle_load_error(_request: Request, exc: DataLoadError) -> JSONResponse:
        return JSONResponse(status_code=500, content={"detail": str(exc)})

    @app.exception_handler(ImportError)
    async def handle_import_error(_request: Request, exc: ImportError) -> JSONResponse:
        return JSONResponse(status_code=500, content={"detail": str(exc)})


# Default ASGI application instance for `uvicorn src.web.server:app --reload`
app = create_app()
