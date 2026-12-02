"""
FastAPI routes for listing generated scenarios, launching asynchronous
DistrictGenerator simulations via SimulationJobManager, and polling job status
and per-building simulation summaries.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any, Dict, List, Optional

import pandas as pd
from fastapi import APIRouter, Request
from pydantic import BaseModel, ConfigDict, Field

from src.core.gis_loader import DataValidationError
from src.simulation import SimulationConfig, run_simulation
from src.web.jobs import JobStatus, SimulationJobManager
from src.web.paths import ensure_data_directories, resolve_safe_data_path

# Configure module-level logger
_log = logging.getLogger(__name__)

router = APIRouter(prefix="/api/simulation", tags=["simulation"])


class SimulationRunRequest(BaseModel):
    """Pydantic request contract to dispatch a background DistrictGenerator simulation job."""

    model_config = ConfigDict(extra="forbid")

    scenario_path: str = Field(
        ...,
        min_length=1,
        description="Relative path to scenario CSV under data/interim/scenarios/",
    )  # Target scenario CSV
    env_path: Optional[str] = Field(
        default=None,
        description="Optional relative path to .env configuration file under data/raw/",
    )  # Optional DG .env path
    generate_pv: bool = Field(default=True, description="Run decentral PV/STC sizing and export generation")
    calc_user_profiles: bool = Field(default=True, description="Calculate stochastic user demand profiles")
    save_user_profiles: bool = Field(default=True, description="Save timeseries demand CSVs to disk")
    seed: Optional[int] = Field(default=None, description="Optional integer RNG seed for reproducibility")


# ------------------ Route Endpoints ------------------

@router.get("/scenarios")
def list_available_scenarios(request: Request) -> List[Dict[str, Any]]:
    """
    List all DistrictGenerator scenario CSV files available in data/interim/scenarios/.

    Params:
        request: Active FastAPI Request
    Returns:
        Sorted list of scenario metadata dictionaries (name, rel_path, building_count, has_report)
    Raises:
        None
    """
    project_root: Path = request.app.state.project_root
    dirs = ensure_data_directories(project_root)

    items: List[Dict[str, Any]] = []
    for csv_path in sorted(dirs["scenarios"].glob("*.csv")):
        if csv_path.name.endswith("_preprocessing_report.csv"):
            continue
        report_path = csv_path.with_name(f"{csv_path.stem}_preprocessing_report.csv")
        building_count = _count_scenario_rows(csv_path)
        items.append(
            {
                "scenario_name": csv_path.stem,
                "name": csv_path.name,
                "rel_path": csv_path.relative_to(project_root).as_posix(),
                "building_count": building_count,
                "has_report": report_path.is_file(),
                "report_rel_path": (
                    report_path.relative_to(project_root).as_posix() if report_path.is_file() else None
                ),
            }
        )

    return items


@router.post("/run")
def start_simulation_job(request: Request, payload: SimulationRunRequest) -> Dict[str, Any]:
    """
    Validate simulation inputs and enqueue a background DistrictGenerator run.

    Params:
        request: Active FastAPI Request
        payload: Validated SimulationRunRequest
    Returns:
        Serialized initial JobStatus dictionary
    Raises:
        FileNotFoundError: If scenario_path or env_path does not exist
        DataValidationError: If scenario_path is not a .csv file or escapes data/
    """
    project_root: Path = request.app.state.project_root
    dirs = ensure_data_directories(project_root)
    job_manager: SimulationJobManager = request.app.state.job_manager

    scenario_file = resolve_safe_data_path(project_root, payload.scenario_path, must_exist=True)
    if scenario_file.suffix.lower() != ".csv":
        raise DataValidationError(f"Scenario file must have a '.csv' extension, got {scenario_file.suffix!r}.")

    resolved_env: Optional[str] = None
    if payload.env_path is not None and len(payload.env_path.strip()) > 0:
        env_file = resolve_safe_data_path(project_root, payload.env_path, must_exist=True)
        resolved_env = str(env_file)

    sim_config = SimulationConfig(
        scenario_path=scenario_file,
        env_path=resolved_env,
        result_dir=dirs["demands"].parent,
        calc_user_profiles=payload.calc_user_profiles,
        save_user_profiles=payload.save_user_profiles,
        generate_pv=payload.generate_pv,
        seed=payload.seed,
    )

    def _execute_sim() -> Dict[str, Any]:
        """Background worker closure executing run_simulation and persisting summary JSON."""
        sim_result = run_simulation(sim_config)
        summaries_payload = [item.model_dump(mode="json") for item in sim_result.building_summaries]

        # Persist summary JSON so Tab 5 occupancy diagnostics remain available across sessions
        summary_json_path = dirs["evaluations"] / f"{sim_result.run_contract.scenario_name}_sim_summary.json"
        summary_json_path.write_text(json.dumps(summaries_payload, indent=2), encoding="utf-8")

        return {
            "run_contract": {
                "scenario_name": sim_result.run_contract.scenario_name,
                "scenario_csv_path": sim_result.run_contract.scenario_csv_path.resolve()
                .relative_to(project_root.resolve())
                .as_posix(),
                "result_dir": sim_result.run_contract.result_dir.resolve()
                .relative_to(project_root.resolve())
                .as_posix(),
                "demands_dir": sim_result.run_contract.demands_dir.resolve()
                .relative_to(project_root.resolve())
                .as_posix(),
                "generation_dir": sim_result.run_contract.generation_dir.resolve()
                .relative_to(project_root.resolve())
                .as_posix(),
                "generate_pv": sim_result.run_contract.generate_pv,
            },
            "summary_json_path": summary_json_path.relative_to(project_root).as_posix(),
            "building_summaries": summaries_payload,
        }

    status: JobStatus = job_manager.submit(
        scenario_name=scenario_file.stem,
        task_fn=_execute_sim,
    )
    return status.model_dump(mode="json")


@router.get("/jobs")
def list_simulation_jobs(request: Request) -> List[Dict[str, Any]]:
    """
    List all tracked background simulation jobs ordered newest first.

    Params:
        request: Active FastAPI Request
    Returns:
        List of serialized JobStatus dictionaries
    Raises:
        None
    """
    job_manager: SimulationJobManager = request.app.state.job_manager
    return [job.model_dump(mode="json") for job in job_manager.list_jobs()]


@router.get("/jobs/{job_id}")
def get_simulation_job(request: Request, job_id: str) -> Dict[str, Any]:
    """
    Poll the current status and result payload of a single simulation job.

    Params:
        request: Active FastAPI Request
        job_id: Unique job identifier returned by POST /api/simulation/run
    Returns:
        Serialized JobStatus dictionary
    Raises:
        FileNotFoundError: If job_id does not exist
    """
    job_manager: SimulationJobManager = request.app.state.job_manager
    job = job_manager.get_job(job_id)
    if job is None:
        raise FileNotFoundError(f"Simulation job not found: {job_id}")
    return job.model_dump(mode="json")


# ------------------ Helper Functions ------------------

def _count_scenario_rows(csv_path: Path) -> Optional[int]:
    """
    Safely count building rows in a semicolon-delimited scenario CSV without raising on malformed files.

    Params:
        csv_path: Path to scenario CSV
    Returns:
        Integer row count, or None if the CSV cannot be parsed
    Raises:
        None
    """
    try:
        df = pd.read_csv(csv_path, sep=";", usecols=[0])
        return int(len(df))
    except (OSError, ValueError, KeyError, IndexError) as exc:
        _log.warning(f"Could not count rows in scenario CSV '{csv_path.name}': {exc}")
        return None
