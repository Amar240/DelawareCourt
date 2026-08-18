"""`python -m api` — run the dev server with uvicorn.

Equivalent to `uvicorn api.main:app --host $API_HOST --port $API_PORT`, kept
here so there is one command to remember. `--reload` is intentionally not the
default (it forks a watcher process, which should be an opt-in); pass
`API_RELOAD=1` to enable it.
"""

from __future__ import annotations

import os

import uvicorn


def main() -> None:
    uvicorn.run(
        "api.main:app",
        host=os.environ.get("API_HOST", "127.0.0.1"),
        port=int(os.environ.get("API_PORT", "8000")),
        reload=os.environ.get("API_RELOAD", "").lower() in ("1", "true", "yes"),
    )


if __name__ == "__main__":
    main()
