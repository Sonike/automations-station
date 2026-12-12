import importlib
import os
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))


@pytest.fixture
def station(tmp_path, monkeypatch):
    """astation, imported fresh against an empty data folder and a fake Home Assistant."""
    monkeypatch.setenv("ASTATION_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("HA_URL", "http://homeassistant.local:8123")
    monkeypatch.setenv("HA_TOKEN", "fake-token-for-tests")
    monkeypatch.chdir(tmp_path)
    sys.modules.pop("astation", None)
    mod = importlib.import_module("astation")
    from fake_ha import FakeHA
    ha = FakeHA()
    monkeypatch.setattr(mod, "api", ha.api)
    monkeypatch.setattr(mod, "registry", ha.get_registry)
    monkeypatch.setattr(mod, "SPEAK", False)
    mod.fake = ha
    return mod
