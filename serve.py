"""Run the service with the server-layer timeouts set explicitly.

Running `uvicorn app.main:app` directly also works, but it leaves the
server-layer timeouts at their defaults. The whole point of this service is
that you set them on purpose, so this is the supported entrypoint.
"""

from __future__ import annotations

import os

import uvicorn

from app.config import Settings

if __name__ == "__main__":
    settings = Settings()  # also validates that the budget is ordered
    uvicorn.run(
        "app.main:app",
        host=os.getenv("HOST", "127.0.0.1"),
        port=int(os.getenv("PORT", 8000)),
        reload=bool(os.getenv("RELOAD")),
        # Server layer of the budget -- outside the handler, inside the proxy.
        timeout_keep_alive=int(settings.server_keepalive_s),
        # Let in-flight requests finish on SIGTERM instead of being cut off.
        timeout_graceful_shutdown=int(settings.drain_timeout_s),
        access_log=True,
    )
