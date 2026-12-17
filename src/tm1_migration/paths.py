"""Where the app keeps its files. Everything is relative to the project root unless overridden."""

from __future__ import annotations

import os
from pathlib import Path

PROJECT_ROOT = Path(os.environ.get("TM1MM_HOME", Path(__file__).resolve().parents[2]))
CONFIG_PATH = Path(os.environ.get("TM1MM_CONFIG", PROJECT_ROOT / "connections.yaml"))
DATA_DIR = PROJECT_ROOT / "data"
CACHE_DIR = DATA_DIR / "cache"
PACKAGES_DIR = DATA_DIR / "packages"
SETTINGS_PATH = DATA_DIR / "settings.json"
REPORTS_DIR = PROJECT_ROOT / "reports"
# Health Check and PAW Workbench live beside this project; their connections.yaml can be imported.
SIBLING_CONFIGS = [PROJECT_ROOT.parent / "TM1 Health Check" / "connections.yaml",
                   PROJECT_ROOT.parent / "paw-workbench" / "connections.yaml"]
DEPLOYS_DIR = DATA_DIR / "deploys"  # one folder per deploy run: plan, log, backup of what changed on the Target
EXEC_LOG = DATA_DIR / "logs" / "execution.log"  # the execution log (Settings page: view and download)
