"""
Lightweight thread-safe background job manager for long-running
DistrictGenerator simulations dispatched from FastAPI routes.
"""

from __future__ import annotations

import logging
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional

from pydantic import BaseModel, ConfigDict, Field

from src.core.gis_loader import DataValidationError

# Configure module-level logger
_log = logging.getLogger(__name__)


class JobStatus(BaseModel):
    """Pydantic status contract for an asynchronous background simulation job."""

    model_config = ConfigDict(extra="forbid")

    job_id: str = Field(..., min_length=1, description="Unique hex job identifier")
    scenario_name: str = Field(..., min_length=1, description="Target scenario stem")
    status: str = Field(
        default="queued",
        description="Lifecycle state: 'queued', 'running', 'completed', or 'failed'",
    )  # Job lifecycle state
    created_at: str = Field(..., description="UTC ISO-8601 submission timestamp")
    started_at: Optional[str] = Field(default=None, description="UTC ISO-8601 execution start timestamp")
    finished_at: Optional[str] = Field(default=None, description="UTC ISO-8601 completion timestamp")
    error: Optional[str] = Field(default=None, description="Error message if status == 'failed'")
    result: Optional[Dict[str, Any]] = Field(
        default=None,
        description="Serialized simulation contract and per-building summaries on success",
    )  # Serialized job result payload


class SimulationJobManager:
    """
    Manages background execution of CPU-bound DistrictGenerator simulation tasks
    without blocking FastAPI request handlers.
    """

    def __init__(self, max_workers: int = 2) -> None:
        """
        Initialize the thread pool and internal job registry.

        Params:
            max_workers: Maximum concurrent background simulation workers (must be >= 1)
        Returns:
            None
        Raises:
            DataValidationError: If max_workers is not a positive integer
        """
        if isinstance(max_workers, bool) or not isinstance(max_workers, int) or max_workers <= 0:
            raise DataValidationError("max_workers must be a positive integer.")

        self._executor: ThreadPoolExecutor = ThreadPoolExecutor(
            max_workers=max_workers,
            thread_name_prefix="dg_sim_worker",
        )  # Background worker pool
        self._lock: threading.Lock = threading.Lock()  # Protects _jobs dictionary
        self._jobs: Dict[str, JobStatus] = {}          # Active and completed jobs

    # ------------------ Public Functions ------------------

    def submit(
        self,
        scenario_name: str,
        task_fn: Callable[[], Dict[str, Any]],
    ) -> JobStatus:
        """
        Register a new background job and submit task_fn to the worker pool.

        Params:
            scenario_name: Non-empty scenario identifier associated with the job
            task_fn: Zero-argument callable returning a JSON-serializable result dictionary
        Returns:
            Deep copy of the initial queued JobStatus model
        Raises:
            DataValidationError: If scenario_name is empty or task_fn is not callable
        """
        if scenario_name is None or not isinstance(scenario_name, str) or len(scenario_name.strip()) == 0:
            raise DataValidationError("scenario_name must be a non-empty string.")
        if not callable(task_fn):
            raise DataValidationError("task_fn must be callable.")

        job_id = uuid.uuid4().hex[:12]
        initial = JobStatus(
            job_id=job_id,
            scenario_name=scenario_name.strip(),
            status="queued",
            created_at=self._utc_now(),
        )
        with self._lock:
            self._jobs[job_id] = initial

        self._executor.submit(self._run_wrapper, job_id, task_fn)
        _log.info(f"Queued simulation job {job_id} for scenario '{scenario_name}'.")
        return initial.model_copy(deep=True)

    def get_job(self, job_id: str) -> Optional[JobStatus]:
        """
        Retrieve a deep copy of a job's current status, or None if not found.

        Params:
            job_id: Job identifier string
        Returns:
            JobStatus copy or None
        Raises:
            None
        """
        with self._lock:
            job = self._jobs.get(job_id)
            return job.model_copy(deep=True) if job is not None else None

    def list_jobs(self) -> List[JobStatus]:
        """
        Return deep copies of all tracked jobs ordered newest first.

        Params:
            None
        Returns:
            List of JobStatus instances
        Raises:
            None
        """
        with self._lock:
            items = [job.model_copy(deep=True) for job in self._jobs.values()]
        return sorted(items, key=lambda item: item.created_at, reverse=True)

    def shutdown(self, wait: bool = False) -> None:
        """
        Shut down the underlying ThreadPoolExecutor cleanly.

        Params:
            wait: Whether to block until running tasks finish
        Returns:
            None
        Raises:
            None
        """
        self._executor.shutdown(wait=wait)

    # ------------------ Helper Functions ------------------

    def _run_wrapper(
        self,
        job_id: str,
        task_fn: Callable[[], Dict[str, Any]],
    ) -> None:
        """
        Execute task_fn inside the worker thread and record running, completed, or failed status.

        Params:
            job_id: Job identifier string
            task_fn: Callable returning serialized simulation output dictionary
        Returns:
            None
        Raises:
            None
        """
        self._update_job(job_id, status="running", started_at=self._utc_now())
        try:
            payload = task_fn()
            self._update_job(
                job_id,
                status="completed",
                finished_at=self._utc_now(),
                result=payload,
            )
            _log.info(f"Simulation job {job_id} completed successfully.")
        except Exception as exc:
            _log.error(f"Simulation job {job_id} failed: {exc}")
            self._update_job(
                job_id,
                status="failed",
                finished_at=self._utc_now(),
                error=f"{type(exc).__name__}: {exc}",
            )

    def _update_job(self, job_id: str, **updates: Any) -> None:
        """
        Atomically update fields on an existing JobStatus entry.

        Params:
            job_id: Target job identifier
            updates: Field keyword overrides for JobStatus
        Returns:
            None
        Raises:
            None
        """
        with self._lock:
            current = self._jobs.get(job_id)
            if current is not None:
                self._jobs[job_id] = current.model_copy(update=updates)

    @staticmethod
    def _utc_now() -> str:
        """
        Return the current UTC timestamp formatted as an ISO-8601 string.

        Params:
            None
        Returns:
            ISO-8601 UTC timestamp string
        Raises:
            None
        """
        return datetime.now(timezone.utc).isoformat()
