"""Apply container-start settings before launching Gunicorn.

The admin panel persists overrides on the mounted data volume. Flask reads
those before importing application modules, but Gunicorn needs its thread and
timeout settings before Flask starts, so this tiny entrypoint applies just
those two safe, restart-required values first.
"""

from __future__ import annotations

import json
import os
from pathlib import Path


def main() -> None:
    profile_file = Path(os.getenv("PROFILE_STORE_FILE", "/app/data/profiles.json"))
    settings_file = profile_file.parent / "settings.json"
    try:
        settings = json.loads(settings_file.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        settings = {}
    if isinstance(settings, dict):
        for key in ("SYNCMETA_GUNICORN_THREADS", "SYNCMETA_GUNICORN_TIMEOUT"):
            value = settings.get(key)
            if value is not None:
                os.environ[key] = str(value)

    threads = os.getenv("SYNCMETA_GUNICORN_THREADS", "8")
    timeout = os.getenv("SYNCMETA_GUNICORN_TIMEOUT", "120")
    os.execvp("gunicorn", [
        "gunicorn", "--bind", "0.0.0.0:8080", "--workers", "1",
        "--threads", threads, "--timeout", timeout, "web:app",
    ])


if __name__ == "__main__":
    main()
