"""Start the gateway: ``python -m src``.

Loads ``./.env`` when that file exists (variables already set in the
environment win), then serves ``src.main:app`` with uvicorn on ``HOST``
(default ``0.0.0.0``) and ``PORT`` (default ``8100``).

The ``.env`` file is loaded before the app is imported, because some settings
(the audit sink URL, the rate limit, the registry) are read at import time.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import Mapping, Optional, Tuple

DEFAULT_HOST = "0.0.0.0"
DEFAULT_PORT = 8100
ENV_FILE = ".env"


def load_env_file(path: Path) -> bool:
    """Load ``path`` into ``os.environ`` without overriding existing variables.

    Returns True when the file was loaded. A missing file is not an error.
    python-dotenv ships with ``uvicorn[standard]``; without it, an existing
    file is reported and skipped rather than half-parsed.
    """
    if not path.is_file():
        return False
    try:
        from dotenv import load_dotenv
    except ImportError:
        print(
            f"warning: {path} exists but python-dotenv is not installed; "
            "not loading it (pip install python-dotenv, or export the variables)",
            file=sys.stderr,
        )
        return False
    load_dotenv(path, override=False)
    return True


def bind_address(env: Mapping[str, str]) -> Tuple[str, int]:
    """Return ``(host, port)`` from ``HOST`` / ``PORT``, with the defaults.

    Raises ValueError for a port that is not an integer in 1-65535.
    """
    host = env.get("HOST", "").strip() or DEFAULT_HOST
    raw_port = env.get("PORT", "").strip()
    if not raw_port:
        return host, DEFAULT_PORT
    try:
        port = int(raw_port)
    except ValueError:
        raise ValueError(f"PORT must be an integer, got {raw_port!r}") from None
    if not 1 <= port <= 65535:
        raise ValueError(f"PORT must be between 1 and 65535, got {port}")
    return host, port


def main(env_file: Optional[Path] = None) -> int:
    load_env_file(env_file if env_file is not None else Path.cwd() / ENV_FILE)
    try:
        host, port = bind_address(os.environ)
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    import uvicorn

    uvicorn.run("src.main:app", host=host, port=port)
    return 0


if __name__ == "__main__":
    sys.exit(main())
