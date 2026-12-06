from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from econ_calendar.config import load_settings
from econ_calendar.db import open_store
from econ_calendar.normalize import EventCatalog

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "tests" / "fixtures"


@pytest.fixture
def home(tmp_path: Path) -> Path:
    shutil.copytree(ROOT / "config", tmp_path / "config")
    return tmp_path


@pytest.fixture
def settings(home: Path, monkeypatch):
    for k in ("ECON_CAL_USER_AGENT", "BLS_API_KEY", "BEA_API_KEY", "CENSUS_API_KEY", "ECON_CAL_IMESSAGE_TO"):
        monkeypatch.delenv(k, raising=False)
    s = load_settings(home)
    s.ensure_dirs()
    return s


@pytest.fixture
def ppi_unvalidated(settings):
    """Every shipped parser is now validated on real data; tests of the trust gate
    downgrade PPI to a synthetic-only parser."""
    settings.event_defs()["ppi"]["actual"]["validated"] = "synthetic_fixture"
    return settings


@pytest.fixture
def catalog(settings) -> EventCatalog:
    return EventCatalog(settings.event_defs(), settings.events.get("allow_unvalidated_parsers", False))


@pytest.fixture
def store(settings, catalog):
    st = open_store(settings.db_path, catalog)
    yield st
    st.close()


def fixture_bytes(rel: str) -> bytes:
    return (FIXTURES / rel).read_bytes()
