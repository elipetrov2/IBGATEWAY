"""Uvicorn launcher for IBKR Paper Trading & Chart Terminal."""

import uvicorn

from app.config import settings

# --- Server Entrypoint ---
# Runs FastAPI in a single worker process with auto-reload disabled.
# Keeping reload=False avoids spawning duplicate processes that would compete
# for the same IB Gateway clientId on local port 4002 (Error 326).
if __name__ == "__main__":
    uvicorn.run(
        "app.main:app",
        host=settings.app_host,
        port=settings.app_port,
        reload=False,
    )
