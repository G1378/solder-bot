"""Serial diagnostics: python -m desolder_station.diagnose [PORT] [BAUD]

Lists the serial ports, opens the given port (default: the one in config/machine.yaml or data/local.json),
probes for GRBL (soft reset + status) and Marlin (M115), and prints exactly what the board answers.
"""
from __future__ import annotations

import json
import sys
import time

from .settings import Settings


def list_ports() -> list[str]:
    from serial.tools import list_ports as lp
    ports = list(lp.comports())
    if not ports:
        print("No serial ports detected. Check the USB cable / driver (CH340 or FTDI driver on Windows).")
    for p in ports:
        print(f"  {p.device:12s} {p.description}  [{p.hwid}]")
    return [p.device for p in ports]


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    try:
        import serial
        if not hasattr(serial, "Serial"):
            print("The installed 'serial' module is NOT pyserial. Run: pip uninstall serial && pip install --force-reinstall pyserial")
            return 2
    except ImportError:
        print("pyserial is not installed. Run: pip install pyserial")
        return 2
    s = Settings()
    port = argv[0] if argv else None
    baud = int(argv[1]) if len(argv) > 1 else 115200
    if port is None:
        try:
            port = json.loads((s.data_dir / "local.json").read_text()).get("port")  # type: ignore[operator]
        except Exception:
            port = None
        if port is None:
            from .config.loader import ConfigStore
            port = ConfigStore(s.config_dir).machine.connection.port  # type: ignore[arg-type]
    print("Serial ports found:")
    avail = list_ports()
    from .motion.grbl import resolve_port
    from .motion.base import MotionError
    try:
        port = resolve_port(port)
    except MotionError as exc:
        print(f"Port problem: {exc.message}\n -> {exc.hint}")
        return 1
    print(f"\nOpening {port} at {baud} baud ...")
    try:
        ser = serial.Serial(port, baud, timeout=0.2, write_timeout=2)
    except Exception as exc:
        print(f"FAILED to open {port}: {exc}")
        print("-> 'Access is denied' / 'PermissionError' means another program (Arduino IDE, another copy of this app) holds the port.")
        print("-> 'could not open port' / 'FileNotFound' means the name is wrong. Detected: " + (", ".join(avail) or "none"))
        return 1
    print("Port opened. Waiting 2.5 s for the board to boot, then probing for GRBL and Marlin ...")
    with ser:
        time.sleep(2.5)
        ser.reset_input_buffer()
        ser.write(b"\x18")
        time.sleep(1.0)
        ser.write(b"?")
        time.sleep(0.5)
        ser.write(b"\nM115\n")  # the leading newline flushes the GRBL bytes out of Marlin's buffer
        end = time.time() + 3.0
        buf = b""
        while time.time() < end:
            buf += ser.read(256)
    lines = [ln.strip() for ln in buf.decode("ascii", "replace").split("\n") if ln.strip()]
    for line in lines:
        print("  <", line)
    if any("FIRMWARE_NAME:Marlin" in ln for ln in lines):
        found = "marlin"
    elif any(ln.startswith(("Grbl", "<", "[MSG")) for ln in lines):
        found = "grbl"
    else:
        print("\nNo recognised answer. Check the 12 V supply and USB cable, and try baud 250000 (stock Geeetech firmware).")
        return 1
    print(f"\nThe board is running {found.upper()} at {baud} baud.")
    try:
        from .config.loader import ConfigStore
        configured = ConfigStore(s.config_dir).machine.connection.driver  # type: ignore[arg-type]
    except Exception as exc:
        print(f"Could not read machine.yaml: {exc}")
        return 1
    if configured != found:
        print(f"MISMATCH: machine.yaml says driver: {configured}. Change it to driver: {found} and restart the app.")
        return 1
    print(f"OK: machine.yaml also says driver: {found}.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
