"""FastAPI API routers for pipelines, simulation execution, and results/evaluation."""

from src.web.routes.pipelines import router as pipelines_router
from src.web.routes.results import router as results_router
from src.web.routes.simulation import router as simulation_router

__all__ = [
    "pipelines_router",
    "results_router",
    "simulation_router",
]
