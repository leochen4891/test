"""The timeout budget, defined in exactly one place.

The single most important idea in this service: an HTTP request crosses
several layers, each with its own timeout, and *the shortest one wins*.
If an outer layer times out first, it severs the connection mid-flight and
the caller gets an opaque 502/504 with no explanation.

So the timeouts are laid out innermost-shortest. The handler always gives
up before the server does, the server before the proxy, the proxy before
the client. Whoever fails, fails *cleanly*, with a real error body.

    handler (3s)  <  server (5s)  <  proxy (10s)  <  client (15s)
    |                |               |               |
    | asyncio        | uvicorn       | nginx / ALB   | requests / httpx
    | .wait_for      | keep-alive    | proxy_read_   | timeout=
    |                |               | timeout       |
"""

from __future__ import annotations

import os
from dataclasses import dataclass


def _f(name: str, default: float) -> float:
    return float(os.getenv(name, default))


def _i(name: str, default: int) -> int:
    return int(os.getenv(name, default))


@dataclass
class Settings:
    # --- the budget, innermost first -------------------------------------
    # How long a single synchronous task may run before we give up on it.
    handler_timeout_s: float = _f("HANDLER_TIMEOUT_S", 3.0)
    # What uvicorn holds an idle connection open for. > handler.
    server_keepalive_s: float = _f("SERVER_KEEPALIVE_S", 5.0)
    # What you would set as proxy_read_timeout upstream. > server.
    proxy_timeout_s: float = _f("PROXY_TIMEOUT_S", 10.0)
    # What a client should set. > proxy. Never leave this unset.
    client_timeout_s: float = _f("CLIENT_TIMEOUT_S", 15.0)

    # --- background jobs (the 202 path) ----------------------------------
    # Background work is not holding a socket open, so it gets a longer
    # leash than the synchronous handler -- that is the entire point of it.
    job_timeout_s: float = _f("JOB_TIMEOUT_S", 30.0)
    # Backpressure: how many jobs may run at once. Past this they queue.
    job_concurrency: int = _i("JOB_CONCURRENCY", 4)
    # In-process store is bounded so a long-lived server cannot leak memory.
    job_retention: int = _i("JOB_RETENTION", 1000)
    # How long shutdown waits for in-flight jobs before cancelling them.
    drain_timeout_s: float = _f("DRAIN_TIMEOUT_S", 10.0)

    def __post_init__(self) -> None:
        # A misordered budget is a real bug, so refuse to boot on one.
        ladder = [
            ("handler_timeout_s", self.handler_timeout_s),
            ("server_keepalive_s", self.server_keepalive_s),
            ("proxy_timeout_s", self.proxy_timeout_s),
            ("client_timeout_s", self.client_timeout_s),
        ]
        for (lo_name, lo), (hi_name, hi) in zip(ladder, ladder[1:]):
            if lo >= hi:
                raise ValueError(
                    f"timeout budget is inverted: {lo_name}={lo} must be less "
                    f"than {hi_name}={hi}. The innermost layer has to give up "
                    f"first, or the outer one cuts the connection instead."
                )
