import shutil
from pathlib import Path

import pytest

from desolder_station.services import Station
from desolder_station.settings import Settings

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def settings(tmp_path):
    shutil.copytree(ROOT / "config", tmp_path / "config")
    return Settings(root=tmp_path, config_dir=tmp_path / "config", data_dir=tmp_path / "data",
                    simulate=True, sim_speed=500.0, token=None)


@pytest.fixture
async def station(settings):
    st = Station(settings)
    await st.start()
    yield st
    await st.stop()


@pytest.fixture
async def ready(station):
    """Station with a homed simulator."""
    await station.unlock()
    await station.home()
    return station


ALL_ITEMS = ["iron_temp", "template", "wires", "fan", "clear"]
