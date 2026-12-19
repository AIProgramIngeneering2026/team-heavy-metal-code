"""Background execution of persistent Jobs."""

from __future__ import annotations

import logging
from threading import Event, Lock, Thread

from core.dispatcher import Dispatcher
from core.job import JobState
from core.repository import JobRepository
from core.snapshot_source import SnapshotSource

from .events import log_event

logger = logging.getLogger(__name__)


class JobWorker:
    """Process persisted Jobs independently of HTTP requests.

    The first version supports one active application instance
    with one background worker, as defined in ADR-0002.
    """

    def __init__(
            self,
            repository: JobRepository,
            source: SnapshotSource,
            dispatcher: Dispatcher,
            *,
            poll_interval: float = 0.1,
    ) -> None:
        if poll_interval <= 0:
            raise ValueError("Poll interval must be positive")

        self._repository = repository
        self._source = source
        self._dispatcher = dispatcher
        self._poll_interval = poll_interval

        self._stop_event = Event()
        self._lifecycle_lock = Lock()
        self._thread: Thread | None = None

    def recover_interrupted(self) -> int:
        """Fail interrupted running Jobs before starting execution."""
        recovered = 0

        for record in self._repository.list_by_state(JobState.RUNNING):
            job = record.job
            job.recover_after_restart()

            self._repository.save(
                job,
                expected_state=JobState.RUNNING,
            )
            recovered += 1

        return recovered

    def process_job(self, job_id: str) -> bool:
        """Claim a created Job and delegate both phases to Dispatcher."""
        with self._repository.claim_created(job_id) as record:
            if record is None:
                return False

            job = record.job
            log_event(
                "job_processing",
                job_id=job.id,
                operation=job.operation,
                correlation_id=record.creation_correlation_id,
                outcome="started",
            )
            resolved = self._dispatcher.prepare_claimed(
                job,
                source=self._source,
                repository=self._repository,
            )
        if resolved is not None:
            # Release the claim only after the running state and SHA are saved.
            self._dispatcher.complete_started(
                job,
                resolved,
                source=self._source,
                repository=self._repository,
            )

        # Both dispatcher paths have persisted the terminal state at this point.
        failure = job.error
        code = failure.get("code") if failure is not None else None
        log_event(
            "job_finished",
            level=logging.WARNING if job.state is JobState.FAILED else logging.INFO,
            job_id=job.id,
            operation=job.operation,
            correlation_id=record.creation_correlation_id,
            outcome=job.state.value,
            error_code=code if isinstance(code, str) else None,
        )
        return True

    def process_next(self) -> bool:
        """Process the first available created Job."""
        for record in self._repository.list_by_state(JobState.CREATED):
            if self.process_job(record.job.id):
                return True

        return False

    def _run_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                processed = self.process_next()

            except Exception as error:
                logger.error(
                    "Background worker iteration failed: %s",
                    type(error).__name__,
                )
                processed = False

            if not processed:
                self._stop_event.wait(self._poll_interval)

    def start(self) -> None:
        """Recover interrupted Jobs and start the background worker."""
        with self._lifecycle_lock:
            if self._thread is not None and self._thread.is_alive():
                return

            self.recover_interrupted()
            self._stop_event.clear()

            self._thread = Thread(
                target=self._run_loop,
                name="job-worker",
                daemon=True,
            )
            self._thread.start()

    def stop(self) -> None:
        """Stop polling and wait for the current Job to finish."""
        with self._lifecycle_lock:
            self._stop_event.set()

            if self._thread is not None:
                self._thread.join()
                self._thread = None
