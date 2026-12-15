import sys
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[1]

if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))


@pytest.fixture(autouse=True)
def isolated_system_settings(monkeypatch, tmp_path):
    """Keep local admin overrides out of tests and test saves out of the admin UI."""
    from app.conf.system_settings import SystemSettings, system_config

    monkeypatch.setattr(system_config, "path", tmp_path / "admin" / "system.json")
    monkeypatch.setattr(system_config, "current", SystemSettings())
