"""Guards the link between machine.yaml's connection.driver and the driver that really runs."""
import sys
import types

import pytest

from desolder_station.config.schema import MachineConfig
from desolder_station.motion.base import MotionError
from desolder_station.motion.grbl import GrblController
from desolder_station.motion.marlin import MarlinController
from desolder_station.services import Station

from test_marlin_driver import FakeMarlin, make_machine


@pytest.mark.parametrize("driver,cls", [("marlin", MarlinController), ("grbl", GrblController)])
def test_station_uses_the_configured_driver(settings, driver, cls):
    settings.simulate = False
    st = Station(settings)
    st.machine.connection.driver = driver
    assert type(st._make_controller()) is cls
    st.db.close()


async def test_grbl_driver_says_when_the_board_is_marlin(monkeypatch):
    machine = make_machine()
    machine.connection.driver, machine.connection.reconnect = "grbl", False

    class SilentToGrbl(FakeMarlin):
        def write(self, data):  # real Marlin ignores the bare soft-reset byte
            super().write(data.replace(b"\x18", b""))

    monkeypatch.setitem(sys.modules, "serial", types.SimpleNamespace(Serial=SilentToGrbl))
    with pytest.raises(MotionError, match="running Marlin"):
        await GrblController(machine).connect()


async def test_marlin_driver_resolves_auto_port(monkeypatch):
    opened = []

    class Recording(FakeMarlin):
        def __init__(self, port, *a, **kw):
            opened.append(port)
            super().__init__(port, *a, **kw)

    monkeypatch.setitem(sys.modules, "serial", types.SimpleNamespace(Serial=Recording))
    monkeypatch.setattr("desolder_station.motion.marlin.resolve_port", lambda want: {"auto": "COM6"}[want])
    machine = make_machine()
    machine.connection.port = "auto"
    ctl = MarlinController(machine)
    await ctl.connect()
    try:
        assert opened == ["COM6"] and ctl.port_in_use == "COM6"
    finally:
        await ctl.disconnect()
