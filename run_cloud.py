"""Single-container cloud entrypoint: runs FastAPI desk + live bot in one Python process."""

from __future__ import annotations

import os

import uvicorn


def main() -> None:
    os.environ.setdefault("RUN_BOT_IN_APP", "true")
    os.environ.setdefault("CLOUD_MODE", "true")
    port = int(os.environ.get("PORT", "8000"))
    uvicorn.run(
        "dashboard.app:app",
        host="0.0.0.0",
        port=port,
        workers=1,
        log_level=os.environ.get("UVICORN_LOG_LEVEL", "warning"),
    )


if __name__ == "__main__":
    main()
