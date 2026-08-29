"""An in-process job store -- the 202 path, with no broker to install.

This is the smallest honest version of what a task queue gives you:
submission returns immediately, work happens elsewhere, the caller polls
for the result. Everything the API does here, Celery/RQ/Sidekiq also do.

What it deliberately does NOT give you, and what you would adopt a real
broker to get:

  * Durability. Jobs live in a dict. Restart the process and they are gone.
  * Retries and dead-lettering. A failure here is final.
  * Distribution. Workers cannot scale beyond this one process.
  * Visibility. No queue depth dashboard, no stuck-job alerting.

If you find yourself wanting any of those four, that is the signal to
graduate to Redis + a worker process. Until then, this is enough, and the
HTTP contract (202 + Location + poll) stays identical across the move --
which is exactly why it is worth starting here.
"""

from __future__ import annotations

import asyncio
import time
import uuid
from collections import deque
from dataclasses import dataclass
from enum import Enum
from typing import Any, Awaitable, Callable, Optional


class JobState(str, Enum):
    QUEUED = "queued"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCELLED = "cancelled"

    @property
    def terminal(self) -> bool:
        return self in (JobState.SUCCEEDED, JobState.FAILED, JobState.CANCELLED)


@dataclass
class Job:
    id: str
    state: JobState
    submitted_at: float
    started_at: Optional[float] = None
    finished_at: Optional[float] = None
    result: Any = None
    error: Optional[str] = None

    def duration_ms(self) -> Optional[float]:
        if self.started_at is None or self.finished_at is None:
            return None
        return round((self.finished_at - self.started_at) * 1000, 3)


class JobStore:
    def __init__(
        self,
        max_concurrency: int = 4,
        job_timeout_s: float = 30.0,
        retention: int = 1000,
    ) -> None:
        self._jobs: dict[str, Job] = {}
        self._order: deque[str] = deque()
        self._tasks: set[asyncio.Task] = set()
        # Backpressure. Submissions past this many run-at-once sit in QUEUED
        # rather than all piling onto the event loop at once.
        self._sem = asyncio.Semaphore(max_concurrency)
        self._job_timeout_s = job_timeout_s
        self._retention = retention

    # -- public API --------------------------------------------------------

    def submit(self, factory: Callable[[], Awaitable[Any]]) -> Job:
        """Register a job and start it in the background. Returns immediately."""
        job = Job(
            id=uuid.uuid4().hex,
            state=JobState.QUEUED,
            submitted_at=time.time(),
        )
        self._jobs[job.id] = job
        self._order.append(job.id)
        self._evict()

        task = asyncio.create_task(self._run(job, factory), name=f"job-{job.id}")
        # Hold a strong reference. Without this the event loop is free to
        # garbage-collect the task mid-flight -- a genuinely nasty and very
        # common asyncio bug.
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return job

    def get(self, job_id: str) -> Optional[Job]:
        return self._jobs.get(job_id)

    @property
    def in_flight(self) -> int:
        return len(self._tasks)

    async def drain(self, timeout: float) -> None:
        """Let in-flight jobs finish on shutdown, then cancel the stragglers."""
        if not self._tasks:
            return
        _, pending = await asyncio.wait(set(self._tasks), timeout=timeout)
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)

    # -- internals ---------------------------------------------------------

    async def _run(self, job: Job, factory: Callable[[], Awaitable[Any]]) -> None:
        try:
            async with self._sem:
                job.state = JobState.RUNNING
                job.started_at = time.time()
                job.result = await asyncio.wait_for(factory(), self._job_timeout_s)
                job.state = JobState.SUCCEEDED
        except asyncio.TimeoutError:
            job.state = JobState.FAILED
            job.error = f"job exceeded its {self._job_timeout_s}s budget"
        except asyncio.CancelledError:
            job.state = JobState.CANCELLED
            job.error = "cancelled: server shutting down"
            raise
        except Exception as exc:  # a failed job must not kill the server
            job.state = JobState.FAILED
            job.error = f"{type(exc).__name__}: {exc}"
        finally:
            job.finished_at = time.time()

    def _evict(self) -> None:
        """Bound the store. Drop the oldest *finished* jobs past retention."""
        while len(self._order) > self._retention:
            oldest = self._order[0]
            job = self._jobs.get(oldest)
            if job is not None and not job.state.terminal:
                break  # never evict work that is still running
            self._order.popleft()
            self._jobs.pop(oldest, None)
