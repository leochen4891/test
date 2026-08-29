"""Tests for both models, including the failure modes that actually bite."""

from __future__ import annotations

import time

import pytest
from fastapi.testclient import TestClient

from app.main import app

SAMPLE = "the quick brown fox jumps over the lazy dog the fox"


@pytest.fixture
def client():
    # The context manager is required: it runs lifespan, which is what
    # builds app.state.settings and app.state.jobs.
    with TestClient(app) as c:
        yield c


def _poll(client, job_id, timeout_s=5.0):
    """Poll a job to a terminal state, the way a real client would."""
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        body = client.get(f"/v1/jobs/{job_id}").json()
        if body["state"] in ("succeeded", "failed", "cancelled"):
            return body
        time.sleep(0.02)
    pytest.fail(f"job {job_id} never reached a terminal state")


# --- health ---------------------------------------------------------------


def test_healthz_reports_the_timeout_budget(client):
    body = client.get("/healthz").json()
    assert body["status"] == "ok"
    budget = body["timeout_budget_s"]
    # The ladder must be strictly increasing outward.
    assert budget["handler"] < budget["server_keepalive"]
    assert budget["server_keepalive"] < budget["proxy"]
    assert budget["proxy"] < budget["client"]


# --- synchronous path -----------------------------------------------------


def test_process_returns_the_result_directly(client):
    r = client.post("/v1/process", json={"text": SAMPLE})
    assert r.status_code == 200
    result = r.json()["result"]
    assert result["words"] == 11
    assert result["unique_words"] == 8
    assert result["top_words"][0] == {"word": "the", "count": 3}
    assert "X-Response-Time-Ms" in r.headers


def test_process_times_out_cleanly_with_504(client):
    # Shrink the handler budget so the test is fast. The endpoint reads the
    # budget from app.state per request, so this takes effect immediately.
    client.app.state.settings.handler_timeout_s = 0.05

    r = client.post("/v1/process", json={"text": SAMPLE, "delay_ms": 400})

    # The point: a *clean* 504 with an actionable body, not a severed
    # connection. This is what the handler-level deadline buys you.
    assert r.status_code == 504
    detail = r.json()["detail"]
    assert detail["error"] == "handler_timeout"
    assert "/v1/jobs" in detail["message"]


def test_process_rejects_empty_text(client):
    assert client.post("/v1/process", json={"text": ""}).status_code == 422


# --- asynchronous path ----------------------------------------------------


def test_submit_returns_202_with_a_location_header(client):
    r = client.post("/v1/jobs", json={"text": SAMPLE})
    assert r.status_code == 202
    body = r.json()
    assert body["state"] in ("queued", "running")
    assert body["result"] is None
    assert r.headers["Location"] == f"/v1/jobs/{body['id']}"


def test_job_runs_to_completion_and_returns_the_same_answer(client):
    sync = client.post("/v1/process", json={"text": SAMPLE}).json()["result"]

    job_id = client.post("/v1/jobs", json={"text": SAMPLE}).json()["id"]
    done = _poll(client, job_id)

    assert done["state"] == "succeeded"
    assert done["error"] is None
    assert done["duration_ms"] is not None
    # Both paths run the identical task, so the answers must agree.
    assert done["result"] == sync


def test_a_slow_job_survives_a_budget_that_would_504_synchronously(client):
    client.app.state.settings.handler_timeout_s = 0.05

    assert client.post(
        "/v1/process", json={"text": SAMPLE, "delay_ms": 300}
    ).status_code == 504

    # Same work, submitted as a job, succeeds -- it is not holding a socket
    # open, so it gets the longer job budget instead.
    job_id = client.post("/v1/jobs", json={"text": SAMPLE, "delay_ms": 300}).json()["id"]
    assert _poll(client, job_id)["state"] == "succeeded"


def test_job_failure_is_reported_not_fatal(client):
    client.app.state.jobs._job_timeout_s = 0.05
    job_id = client.post("/v1/jobs", json={"text": SAMPLE, "delay_ms": 500}).json()["id"]

    done = _poll(client, job_id)
    assert done["state"] == "failed"
    assert "budget" in done["error"]

    # The server is still healthy afterwards -- one bad job must not take
    # the process with it.
    assert client.get("/healthz").status_code == 200


def test_unknown_job_is_404(client):
    r = client.get("/v1/jobs/does-not-exist")
    assert r.status_code == 404
    assert r.json()["detail"]["error"] == "job_not_found"
