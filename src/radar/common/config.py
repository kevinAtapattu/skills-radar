"""Read YAML config files and required environment variables."""
import os
from pathlib import Path

import yaml


def load_config(name: str) -> dict:
    """Return the contents of `config/<name>.yaml` (relative to the working directory)."""
    return yaml.safe_load(Path("config", f"{name}.yaml").read_text()) or {}


def require_env(*names: str) -> dict[str, str]:
    """Return the named environment variables; exit naming every one that is missing or empty."""
    missing = [n for n in names if not os.environ.get(n)]
    if missing:
        raise SystemExit(f"Missing environment variables: {', '.join(missing)}. See .env.example.")
    return {n: os.environ[n] for n in names}
