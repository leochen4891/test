"""A light-task service, showing both models side by side.

    POST /v1/process     synchronous  -> 200 with the result, or 504
    POST /v1/jobs        asynchronous -> 202 with a job id, poll for result
    GET  /v1/jobs/{id}   the poll endpoint
    GET  /healthz        liveness

Use /v1/process. It is the right default for work this size. /v1/jobs is
here so you can feel the difference: what it costs the caller (two round
trips, polling, a job id to track) versus what it buys (no socket held
open, a longer budget, load smoothed by a concurrency cap).
"""

from __future__ import annotations

import asyncio
import time
from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException, Request, Response
from pydantic import BaseModel, Field

from app.config import Settings
from app.jobs import Job, JobStore
from app.tasks import analyze_text


class ProcessRequest(BaseModel):
    text: str = Field(..., min_length=1, max_length=100_000)
    delay_ms: int = Field(
        0,
        ge=0,
        le=60_000,
        description="Artificially slow the task down, to watch timeouts fire.",
    )


@asynccontextmanager
async def lifespan(app: FastAPI):
    settings = Settings()
    app.state.settings = settings
    app.state.jobs = JobStore(
        max_concurrency=settings.job_concurrency,
        job_timeout_s=settings.job_timeout_s,
        retention=settings.job_retention,
    )
    app.state.started_at = time.time()
    yield
    # Graceful shutdown: give running jobs a chance to finish rather than
    # yanking the process out from under them.
    await app.state.jobs.drain(settings.drain_timeout_s)


app = FastAPI(
    title="Light Task Service",
    version="1.0.0",
    summary="Synchronous HTTP for light work, with the 202 upgrade path alongside.",
    lifespan=lifespan,
)


@app.middleware("http")
async def add_timing_header(request: Request, call_next):
    started = time.perf_counter()
    response = await call_next(request)
    elapsed_ms = (time.perf_counter() - started) * 1000
    response.headers["X-Response-Time-Ms"] = f"{elapsed_ms:.2f}"
    return response


# --- the recommended path: synchronous ------------------------------------


@app.post("/v1/process", summary="Process a task and return the result")
async def process(req: ProcessRequest, request: Request) -> dict:
    settings: Settings = request.app.state.settings
    budget = settings.handler_timeout_s
    started = time.perf_counter()

    try:
        # The handler enforces its own deadline. This is the load-bearing
        # line: without it the request runs until some *outer* layer gives
        # up, and the caller gets a severed connection instead of an error
        # they can act on.
        stats = await asyncio.wait_for(
            analyze_text(req.text, req.delay_ms), timeout=budget
        )
    except asyncio.TimeoutError:
        raise HTTPException(
            status_code=504,
            detail={
                "error": "handler_timeout",
                "message": (
                    f"Task exceeded the {budget}s handler budget. Work this "
                    f"slow belongs on POST /v1/jobs instead."
                ),
                "budget_s": budget,
            },
        )

    return {
        "result": stats.as_dict(),
        "took_ms": round((time.perf_counter() - started) * 1000, 3),
    }


# --- the upgrade path: asynchronous ---------------------------------------


def _view(job: Job) -> dict:
    return {
        "id": job.id,
        "state": job.state.value,
        "submitted_at": job.submitted_at,
        "duration_ms": job.duration_ms(),
        "result": job.result.as_dict() if hasattr(job.result, "as_dict") else job.result,
        "error": job.error,
    }


@app.post("/v1/jobs", status_code=202, summary="Submit a task, get a job id back")
async def submit_job(req: ProcessRequest, request: Request, response: Response) -> dict:
    store: JobStore = request.app.state.jobs
    job = store.submit(lambda: analyze_text(req.text, req.delay_ms))
    # 202 + Location is the conventional shape. Clients follow the header
    # rather than hardcoding a URL, so the poll route can move later.
    response.headers["Location"] = f"/v1/jobs/{job.id}"
    return _view(job)


@app.get("/v1/jobs/{job_id}", summary="Poll a job")
async def get_job(job_id: str, request: Request) -> dict:
    store: JobStore = request.app.state.jobs
    job = store.get(job_id)
    if job is None:
        raise HTTPException(
            status_code=404,
            detail={"error": "job_not_found", "id": job_id},
        )
    return _view(job)


# --- operations -----------------------------------------------------------


@app.get("/healthz", summary="Liveness probe")
async def healthz(request: Request) -> dict:
    state = request.app.state
    return {
        "status": "ok",
        "uptime_s": round(time.time() - state.started_at, 3),
        "jobs_in_flight": state.jobs.in_flight,
        "timeout_budget_s": {
            "handler": state.settings.handler_timeout_s,
            "server_keepalive": state.settings.server_keepalive_s,
            "proxy": state.settings.proxy_timeout_s,
            "client": state.settings.client_timeout_s,
        },
    }
