"""A correct client, and the mistake almost everyone makes first.

Run the server, then: python3 client_example.py
"""

from __future__ import annotations

import sys
import time

import httpx

BASE = "http://127.0.0.1:8000"
TEXT = "the quick brown fox jumps over the lazy dog the fox"

# THE RULE: always set an explicit client timeout.
#
# `requests.get(url)` with no timeout waits FOREVER on a hung server -- it
# is the single most common way a healthy client turns into a stuck one.
# httpx defaults to 5s, which is better, but still guess it explicitly so
# it sits deliberately at the outermost rung of your budget.
TIMEOUT = httpx.Timeout(15.0, connect=5.0)


def sync_call(client: httpx.Client) -> None:
    print("== POST /v1/process (synchronous) ==")
    r = client.post("/v1/process", json={"text": TEXT})
    r.raise_for_status()
    body = r.json()
    print(f"  {body['result']['words']} words, took {body['took_ms']}ms")
    print(f"  server-side: {r.headers['X-Response-Time-Ms']}ms\n")


def sync_timeout(client: httpx.Client) -> None:
    print("== POST /v1/process, too slow (watch the 504) ==")
    # Default handler budget is 3s, so 5s of work overruns it.
    r = client.post("/v1/process", json={"text": TEXT, "delay_ms": 5000})
    print(f"  HTTP {r.status_code}: {r.json()['detail']['message']}\n")


def async_call(client: httpx.Client) -> None:
    print("== POST /v1/jobs (asynchronous) ==")
    r = client.post("/v1/jobs", json={"text": TEXT, "delay_ms": 5000})
    job_id = r.json()["id"]
    print(f"  HTTP {r.status_code}, job {job_id}, Location: {r.headers['Location']}")

    # Poll. A real client backs off rather than hammering a fixed interval.
    delay, deadline = 0.1, time.time() + 30
    while time.time() < deadline:
        body = client.get(f"/v1/jobs/{job_id}").json()
        print(f"  ... {body['state']}")
        if body["state"] in ("succeeded", "failed", "cancelled"):
            print(f"  -> {body['state']} in {body['duration_ms']}ms")
            if body["result"]:
                print(f"  -> {body['result']['words']} words")
            return
        time.sleep(delay)
        delay = min(delay * 1.6, 2.0)  # exponential backoff, capped
    print("  gave up waiting")


if __name__ == "__main__":
    try:
        with httpx.Client(base_url=BASE, timeout=TIMEOUT) as client:
            sync_call(client)
            sync_timeout(client)
            async_call(client)
    except httpx.ConnectError:
        sys.exit(f"Could not reach {BASE}. Start it with: python3 serve.py")
