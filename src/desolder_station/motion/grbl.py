"""GRBL 1.1 / FluidNC driver.

Streaming strategy: SIMPLE "send one line, wait for ok" (no character counting). Every motion
command is followed by a wait until the controller reports Idle, which gives exact completion
semantics, simple error attribution and an unambiguous stall watchdog. Short polygon sequences use
``wait=False`` so GRBL's planner buffer keeps moving (ok is only returned while the buffer has room).

Serial IO runs in a dedicated reader thread that hands lines to the event loop with
``call_soon_threadsafe``; real-time bytes (?, !, ~, 0x18, 0x85) are written directly, bypassing
every queue and lock except the tiny write lock.
"""
from __future__ import annotations

import asyncio
import logging
import re
import sys
import threading
import time
from typing import Any, Optional

from ..config.schema import MachineConfig
from . import gcode
from .base import (AlarmError, ControllerDisconnected, MotionAborted, MotionController, MotionError,
                   MotionTimeout, StallError)

log = logging.getLogger(__name__)

GRBL_ERRORS: dict[int, str] = {
    1: "G-code words consist of a letter and a value. Letter was not found.",
    2: "Numeric value format is not valid or missing an expected value.",
    3: "Grbl '$' system command was not recognized or supported.",
    4: "Negative value received for an expected positive value.",
    5: "Homing cycle is not enabled via settings.",
    6: "Minimum step pulse time must be greater than 3 usec.",
    7: "EEPROM read failed. Reset and restored to default values.",
    8: "Grbl '$' command cannot be used unless Grbl is IDLE.",
    9: "G-code locked out during alarm or jog state.",
    10: "Soft limits cannot be enabled without homing also enabled.",
    11: "Max characters per line exceeded. Line was not processed and executed.",
    12: "Grbl '$' setting value exceeds the maximum step rate supported.",
    13: "Safety door detected as opened and door state initiated.",
    14: "Build info or startup line exceeded EEPROM line length limit.",
    15: "Jog target exceeds machine travel. Command ignored.",
    16: "Jog command with no '=' or contains prohibited g-code.",
    17: "Laser mode requires PWM output.",
    20: "Unsupported or invalid g-code command found in block.",
    21: "More than one g-code command from same modal group found in block.",
    22: "Feed rate has not yet been set or is undefined.",
    23: "G-code command in block requires an integer value.",
    24: "Two G-code commands that both require the use of the XYZ axis words were detected in the block.",
    25: "A G-code word was repeated in the block.",
    26: "A G-code command requires XYZ axis words in the block, but none were detected.",
    27: "N line number value is not within the valid range of 1 - 9,999,999.",
    28: "A G-code command was sent, but is missing some required P or L value words in the line.",
    29: "Grbl supports six work coordinate systems G54-G59. G59.1, G59.2 and G59.3 are not supported.",
    30: "The G53 G-code command requires either a G0 seek or G1 feed motion mode to be active.",
    31: "There are unused axis words in the block and G80 motion mode cancel is active.",
    32: "A G2 or G3 arc was commanded but there are no XYZ axis words in the selected plane.",
    33: "The motion command has an invalid target.",
    34: "A G2 or G3 arc, traced with the radius definition, had a mathematical error.",
    35: "A G2 or G3 arc, traced with the offset definition, is missing the IJK offset word.",
    36: "There are unused, leftover G-code words that aren't used by any command in the block.",
    37: "The G43.1 dynamic tool length offset command cannot apply an offset to an axis other than its configured axis.",
    38: "Tool number greater than max supported value.",
}

GRBL_ALARMS: dict[int, str] = {
    1: "Hard limit triggered. Machine position is likely lost due to sudden halt. Re-homing is highly recommended.",
    2: "G-code motion target exceeds machine travel. Machine position safely retained.",
    3: "Reset while in motion. Position cannot be guaranteed. Re-homing is highly recommended.",
    4: "Probe fail. The probe is not in the expected initial state.",
    5: "Probe fail. Probe did not contact the workpiece within the programmed travel.",
    6: "Homing fail. Reset during active homing cycle.",
    7: "Homing fail. Safety door was opened during active homing cycle.",
    8: "Homing fail. Cycle failed to clear limit switch when pulling off.",
    9: "Homing fail. Could not find limit switch within search distance.",
}

ALARM_HINTS: dict[int, str] = {
    1: "Check endstop wiring and that nothing blocks the axis, move the axis off the switch, unlock, then home.",
    2: "Press Unlock. Check pad coordinates and calibration origin against axis limits.",
    3: "Unlock and re-home before running a job.",
    6: "Unlock and home again without interrupting the cycle.",
    8: "Increase $27 (pull-off) or check endstop wiring/noise.",
    9: "Check endstop wiring, $27 and homing direction mask $23, then retry.",
}


def _is_windows() -> bool:
    return sys.platform.startswith("win")


_USB_SERIAL_RE = re.compile(r"arduino|ch340|ch341|ftdi|cp210|usb[- ]?serial|usb serial|acm|usb", re.I)


def resolve_port(want: str) -> str:
    """Return the real port name. 'auto', empty, or a name from the wrong OS (e.g. /dev/ttyUSB0 on Windows)
    triggers auto-detection of the single (preferably USB-serial) port."""
    want = (want or "").strip()
    wrong_os = (_is_windows() and want.startswith("/dev/")) or (not _is_windows() and want.upper().startswith("COM"))
    if want and want.lower() != "auto" and not wrong_os:
        return want
    try:
        from serial.tools import list_ports
        ports = list(list_ports.comports())
    except Exception as exc:
        raise MotionError(f"Cannot list serial ports: {exc}", "Run: pip install --force-reinstall pyserial")
    cand = [p for p in ports if _USB_SERIAL_RE.search(f"{p.description} {p.hwid}")]
    if not cand and not _is_windows():
        cand = ports  # e.g. a Raspberry Pi on-board UART. On Windows this would pick the built-in COM1.
    if len(cand) == 1:
        log.info("Auto-detected serial port %s (%s)", cand[0].device, cand[0].description)
        return cand[0].device
    if not cand:
        raise MotionError("No USB serial port was detected" + (f" (configured name '{want}' is not valid on this OS)" if wrong_os else ""),
                          "Plug in the board's USB cable and check Device Manager > Ports (COM & LPT); install the CH340/FTDI driver if the board is missing there")
    names = ", ".join(f"{p.device} ({p.description})" for p in cand)
    raise MotionError(f"Several serial ports found, cannot choose automatically: {names}",
                      "Choose the port on the Machine page and press Use port")


def error_text(code: int) -> str:
    return GRBL_ERRORS.get(code, f"Unknown GRBL error {code}")


def alarm_text(code: int) -> str:
    return GRBL_ALARMS.get(code, f"Alarm {code} (controller specific, see FluidNC/GRBL documentation)")


class GrblError(MotionError):
    """error:N reply from the controller."""

    def __init__(self, code: int) -> None:
        super().__init__(f"GRBL error {code}: {error_text(code)}", "Check the command and the machine state", code)


_STATUS_RE = re.compile(r"^<([^|>]+)(?:\|(.*))?>$")
_SETTING_RE = re.compile(r"^\$(\d+)=(.*)$")


def _floats(s: str) -> list[float]:
    return [float(v) for v in s.split(",") if v != ""]


def parse_status(line: str) -> Optional[dict[str, Any]]:
    """Parse a GRBL status report like ``<Idle|MPos:1,2,3|FS:0,0|WCO:0,0,0>``.

    Returns dict with state (lowercase), substate, mpos/wpos/wco dicts, feed, spindle,
    buffer {planner, rx}, pins, ov. Returns None when the line is not a status report.
    """
    m = _STATUS_RE.match(line.strip())
    if not m:
        return None
    head, rest = m.group(1), m.group(2)
    state, _, sub = head.partition(":")
    out: dict[str, Any] = {"state": state.strip().lower(), "substate": sub or None}
    for field in (rest or "").split("|"):
        if ":" not in field:
            continue
        k, v = field.split(":", 1)
        try:
            if k in ("MPos", "WPos", "WCO"):
                a = _floats(v)
                if len(a) >= 3:
                    out[k.lower()] = {"x": a[0], "y": a[1], "z": a[2]}
            elif k == "FS":
                a = _floats(v)
                out["feed"] = a[0]
                out["spindle"] = a[1] if len(a) > 1 else 0.0
            elif k == "F":
                out["feed"] = _floats(v)[0]
            elif k == "Bf":
                a = [int(float(i)) for i in v.split(",")]
                out["buffer"] = {"planner": a[0], "rx": a[1] if len(a) > 1 else None}
            elif k == "Pn":
                out["pins"] = v
            elif k == "Ov":
                out["ov"] = _floats(v)
        except (ValueError, IndexError):
            log.debug("Bad status field %s", field)
    return out


def parse_setting(line: str) -> Optional[tuple[int, str]]:
    """Parse ``$22=1`` into (22, '1')."""
    m = _SETTING_RE.match(line.strip())
    return (int(m.group(1)), m.group(2).strip()) if m else None


def settings_warnings(settings: dict[int, str], homing_enabled: bool) -> list[str]:
    """Human readable warnings about GRBL settings (never changes anything)."""
    w: list[str] = []

    def val(n: int) -> Optional[float]:
        try:
            return float(settings[n])
        except (KeyError, ValueError):
            return None

    if val(22) is not None and homing_enabled and val(22) == 0:
        w.append("Homing is disabled in GRBL ($22=0) but machine.yaml expects homing. Set $22=1.")
    if val(22) is not None and not homing_enabled and val(22) == 1:
        w.append("GRBL homing is enabled ($22=1) but machine.yaml has homing.enabled: false.")
    if val(20) is not None and val(20) == 0:
        w.append("Soft limits are disabled ($20=0). Enabling them ($20=1, needs homing) is strongly recommended.")
    if val(13) is not None and val(13) != 0:
        w.append("GRBL reports in inches ($13=1). This software expects millimetres: set $13=0.")
    return w


class GrblController(MotionController):
    """Real GRBL 1.1 / FluidNC controller over a serial port."""

    def __init__(self, machine: MachineConfig) -> None:
        super().__init__(machine)
        self._ser: Any = None
        self._thread: Optional[threading.Thread] = None
        self._stop_evt: Optional[threading.Event] = None
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._wlock = threading.Lock()
        self._cmd_lock = asyncio.Lock()
        self._connect_lock = asyncio.Lock()
        self._pending: Optional[asyncio.Future] = None
        self._collect: list[str] = []
        self._banner: Optional[asyncio.Event] = None
        self._poll_task: Optional[asyncio.Task] = None
        self._reconnect_task: Optional[asyncio.Task] = None
        self._want = False
        self._wco: Optional[dict] = None
        self._last_status = 0.0
        self._status_seq = 0
        self._reset_seq = 0
        self._last_status_line = ""
        self._marlin_seen = False
        self.settings: dict[int, str] = {}
        self.port_in_use: Optional[str] = None

    # ------------------------------------------------------------ serial plumbing
    def _write(self, data: bytes) -> None:
        ser = self._ser
        if ser is None:
            raise ControllerDisconnected("Serial port is not open", "Connect first")
        with self._wlock:
            try:
                ser.write(data)
            except Exception as exc:
                raise ControllerDisconnected(f"Serial write failed: {exc}", "Check the USB cable") from exc

    def _write_rt(self, byte: bytes) -> None:
        """Write a real-time command byte immediately."""
        self._write(byte)

    def _reader(self, ser: Any, stop: threading.Event, loop: asyncio.AbstractEventLoop) -> None:
        while not stop.is_set():
            try:
                raw = ser.readline()
            except Exception as exc:
                if not stop.is_set():
                    loop.call_soon_threadsafe(self._on_port_error, ser, str(exc))
                return
            if not raw:
                continue
            text = raw.decode("ascii", "replace").strip()
            if text:
                loop.call_soon_threadsafe(self._on_line, text)

    def _on_port_error(self, ser: Any, reason: str) -> None:
        if ser is self._ser:
            self._handle_disconnect(f"Serial error: {reason}")

    # ------------------------------------------------------------ connection
    @staticmethod
    def available_ports() -> list[str]:
        try:
            from serial.tools import list_ports
            return [p.device for p in list_ports.comports()]
        except Exception:
            return []

    def _friendly(self, exc: Exception) -> MotionError:
        """Translate low-level failures into a message + suggested fix."""
        if isinstance(exc, MotionError):
            return exc
        port = self.port_in_use or self.machine.connection.port
        text = str(exc)
        low = text.lower()
        avail = self.available_ports()
        seen = f" Detected ports: {', '.join(avail)}." if avail else " No serial ports were detected at all."
        if isinstance(exc, (ImportError, AttributeError)) and "serial" in low:
            return MotionError(f"The pyserial package is missing or shadowed: {text}",
                               "Run: pip uninstall serial && pip install --force-reinstall pyserial")
        if "access is denied" in low or "permission" in low or "errno 13" in low or "busy" in low or "resource" in low:
            return MotionError(f"Cannot open {port}: the port is busy or access was denied ({text}).",
                               "Only one program can use a COM port: close the Arduino IDE / serial monitor / other copies of this app "
                               "(check Task Manager for python.exe), unplug and re-plug the USB cable, then press Connect." + seen)
        if "could not open port" in low or "no such file" in low or "cannot find" in low or "filenotfound" in low or isinstance(exc, FileNotFoundError):
            return MotionError(f"Port {port} was not found ({text}).",
                               f"Pick the right port on the Machine page (Use port).{seen}")
        return MotionError(f"Could not connect to {port}: {text}",
                           "Check the port, baud rate and USB cable." + seen)

    async def connect(self) -> None:
        if self._state.connected:
            return
        self._loop = asyncio.get_running_loop()
        self._want = True
        # A manual connect always wins over the background reconnect loop (Windows allows one opener only).
        if self._reconnect_task and not self._reconnect_task.done() and self._reconnect_task is not asyncio.current_task():
            self._reconnect_task.cancel()
            try:
                await self._reconnect_task
            except BaseException:
                pass
        async with self._connect_lock:
            if self._state.connected:
                return
            try:
                await self._open_and_init()
            except Exception as exc:
                err = self._friendly(exc)
                await self._teardown(err.message)
                log.error("Connect failed: %s", err.message)
                if self.machine.connection.reconnect:
                    self._start_reconnect()
                raise err from exc

    async def _teardown(self, reason: str) -> None:
        """Close the port and leave the driver in a clean 'disconnected' state."""
        if self._poll_task and not self._poll_task.done():
            self._poll_task.cancel()
        self._cleanup_port()
        self._apply(state="disconnected", connected=False, homed=False, last_error=reason)
        self._emit("connection", {"connected": False, "reason": reason})

    async def _open_and_init(self) -> None:
        import serial  # imported lazily so tests run without hardware

        c = self.machine.connection
        loop = asyncio.get_running_loop()
        port = await loop.run_in_executor(None, resolve_port, c.port)
        self.port_in_use = port
        ser = await loop.run_in_executor(None, lambda: serial.Serial(port, c.baud, timeout=0.1, write_timeout=2))
        try:
            ser.reset_input_buffer()
        except Exception:
            pass
        self._ser = ser
        self._stop_evt = threading.Event()
        self._banner = asyncio.Event()
        self._thread = threading.Thread(target=self._reader, args=(ser, self._stop_evt, loop),
                                        name="grbl-reader", daemon=True)
        self._thread.start()
        # Arduino boards reset when the port opens (bootloader ~2 s). Keep nudging with a soft reset until
        # *anything* GRBL-like answers, so slow boots and boards that do not auto-reset both work.
        deadline = loop.time() + 12.0
        next_reset = loop.time() + 0.3
        while not self._banner.is_set():
            now = loop.time()
            if now > deadline:
                if await self._is_marlin():
                    raise MotionError(f"The board on {port} is running Marlin, but machine.yaml selects GRBL",
                                      "Set connection.driver: marlin in config/machine.yaml, then restart the app")
                raise MotionError(f"No answer from the board on {port} at {c.baud} baud",
                                  "Check the baud rate (GRBL default 115200), that GRBL/FluidNC firmware is flashed, "
                                  "the USB cable, and that no other program is using the port. "
                                  "Run: python -m desolder_station.diagnose " + port)
            if now >= next_reset:
                self._write_rt(b"\x18")
                next_reset = now + 1.5
            try:
                await asyncio.wait_for(self._banner.wait(), 0.2)
            except asyncio.TimeoutError:
                pass
        await asyncio.sleep(0.15)
        self._apply(connected=True, state="idle", last_error=None)
        if self._poll_task is None or self._poll_task.done():
            self._poll_task = asyncio.create_task(self._poll(), name="grbl-poll")
        await self._fresh_status()
        await self.read_settings()
        self._emit("connection", {"connected": True})
        log.info("Connected to %s", port)

    async def _is_marlin(self) -> bool:
        """Ask a board that ignored GRBL for M115, which only Marlin-style firmware answers by name."""
        self._marlin_seen = False
        self._write(b"\nM115\n")
        await asyncio.sleep(1.0)
        return self._marlin_seen

    def _cleanup_port(self) -> None:
        if self._stop_evt:
            self._stop_evt.set()
        ser, self._ser = self._ser, None
        if ser is not None:
            try:
                ser.close()
            except Exception:
                pass

    def _fail_pending(self, exc: Exception) -> None:
        p = self._pending
        if p is not None and not p.done():
            p.set_exception(exc)

    def _handle_disconnect(self, reason: str) -> None:
        was = self._state.connected
        self._fail_pending(ControllerDisconnected(reason, "Check the USB cable / power"))
        self._cleanup_port()
        self._apply(state="disconnected", connected=False, homed=False, last_error=reason)
        if was:
            log.error("Controller disconnected: %s", reason)
            self._emit("connection", {"connected": False, "reason": reason})
        if self._want and self.machine.connection.reconnect:
            self._start_reconnect()

    def _start_reconnect(self) -> None:
        if self._reconnect_task and not self._reconnect_task.done():
            return
        self._reconnect_task = asyncio.create_task(self._reconnect_loop(), name="grbl-reconnect")

    async def _reconnect_loop(self) -> None:
        delay = 1.0
        while self._want and not self._state.connected:
            await asyncio.sleep(delay)
            async with self._connect_lock:
                if self._state.connected or not self._want:
                    return
                try:
                    await self._open_and_init()
                    return
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    err = self._friendly(exc)
                    log.warning("Reconnect failed: %s", err.message)
                    await self._teardown(err.message)
                    delay = min(delay * 2, 15.0)

    async def disconnect(self) -> None:
        self._want = False
        for t in (self._poll_task, self._reconnect_task):
            if t and not t.done():
                t.cancel()
        self._fail_pending(ControllerDisconnected("Disconnected by user"))
        self._cleanup_port()
        self._apply(state="disconnected", connected=False, homed=False)
        self._emit("connection", {"connected": False, "reason": "disconnected by user"})

    async def _poll(self) -> None:
        while self._state.connected and self._ser is not None:
            await asyncio.sleep(self.machine.safety.status_poll_ms / 1000.0)
            try:
                self._write_rt(b"?")
            except ControllerDisconnected:
                return

    # ------------------------------------------------------------ line handling
    def _on_line(self, line: str) -> None:
        if "FIRMWARE_NAME:Marlin" in line:
            self._marlin_seen = True
        if self._banner is not None and not self._banner.is_set() and (
                line.startswith(("<", "ok", "error:", "ALARM:", "Grbl", "[MSG:", "[VER:", "$"))):
            self._banner.set()
        st = parse_status(line)
        if st is not None:
            self._handle_status(st, line)
            return
        if line == "ok":
            p = self._pending
            if p is not None and not p.done():
                p.set_result(True)
            return
        if line.startswith("error:"):
            try:
                code = int(line.split(":", 1)[1])
            except ValueError:
                code = -1
            exc = GrblError(code)
            if self._pending is not None and not self._pending.done():
                self._pending.set_exception(exc)
            else:
                self._emit("error", {"message": exc.message, "code": code})
            return
        if line.startswith("ALARM:"):
            try:
                code = int(line.split(":", 1)[1])
            except ValueError:
                code = -1
            msg = alarm_text(code)
            hint = ALARM_HINTS.get(code, "Press Unlock, then home before continuing.")
            self._apply(state="alarm", homed=False, last_error=f"ALARM:{code} {msg}")
            self._emit("alarm", {"code": code, "message": msg, "hint": hint})
            self._fail_pending(AlarmError(f"ALARM:{code} {msg}", hint, code))
            return
        if line.startswith("Grbl ") or line.startswith("GrblHAL") or "FluidNC" in line[:40] and "[" in line:
            self._fail_pending(MotionAborted("Controller was reset"))
            if self._banner is not None:
                self._banner.set()
            return
        if line.startswith("[MSG:"):
            self._emit("message", {"text": line})
            return
        s = parse_setting(line)
        if s:
            self.settings[s[0]] = s[1]
        if self._pending is not None:
            self._collect.append(line)

    def _handle_status(self, st: dict, raw: str) -> None:
        now = time.monotonic()
        self._last_status = now
        self._status_seq += 1
        self._last_status_line = raw
        if "wco" in st:
            self._wco = st["wco"]
        mpos, wpos, wco = st.get("mpos"), st.get("wpos"), self._wco
        if mpos is None and wpos is not None and wco:
            mpos = {k: wpos[k] + wco[k] for k in "xyz"}
        if wpos is None and mpos is not None and wco:
            wpos = {k: mpos[k] - wco[k] for k in "xyz"}
        kw: dict[str, Any] = {"state": st["state"], "connected": True}
        if mpos:
            kw["mpos"] = mpos
        if wpos:
            kw["wpos"] = wpos
        elif mpos:
            kw["wpos"] = dict(mpos)
        if "feed" in st:
            kw["feed"] = st["feed"]
        if "spindle" in st:
            kw["spindle"] = st["spindle"]
        if "buffer" in st:
            kw["buffer"] = st["buffer"]
        if st["state"] == "alarm":
            kw["homed"] = False
        self._apply(**kw)

    # ------------------------------------------------------------ sending
    async def _send(self, line: str, timeout: float = 10.0) -> list[str]:
        if not self._state.connected:
            raise ControllerDisconnected("Controller is not connected", "Connect first")
        async with self._cmd_lock:
            loop = asyncio.get_running_loop()
            fut: asyncio.Future = loop.create_future()
            self._pending = fut
            self._collect = []
            try:
                self._write((line + "\n").encode("ascii"))
                try:
                    await asyncio.wait_for(fut, timeout)
                except asyncio.TimeoutError:
                    raise MotionTimeout(f"No response to '{line}' within {timeout:g}s",
                                        "Check the USB cable and controller state")
                return list(self._collect)
            finally:
                self._pending = None

    async def _fresh_status(self, timeout: float = 2.0) -> None:
        seq = self._status_seq
        self._write_rt(b"?")
        end = time.monotonic() + timeout
        while self._status_seq == seq:
            if time.monotonic() > end:
                raise StallError("Controller did not answer a status request", "Check the USB connection")
            await asyncio.sleep(0.01)

    async def _await_idle(self, kind: str = "move") -> None:
        """Wait until the controller is Idle, with stall / liveness / reset detection."""
        reset0 = self._reset_seq
        await self._fresh_status()
        t0 = time.monotonic()
        last_pos = dict(self._state.mpos)
        last_change = t0
        stall = self.machine.safety.stall_timeout_s
        while True:
            s = self._state
            now = time.monotonic()
            if self._reset_seq != reset0:
                raise MotionAborted("Controller was reset during motion")
            if not s.connected:
                raise ControllerDisconnected("Controller disconnected during motion", "Check the USB cable")
            if s.state == "alarm":
                raise AlarmError(s.last_error or "Alarm", "Press Unlock, then home")
            if s.state in ("idle", "check"):
                return
            if s.mpos != last_pos:
                last_pos, last_change = dict(s.mpos), now
            if s.state == "hold":
                last_change = now
            if now - self._last_status > stall:
                raise StallError(f"No status from controller for {stall:g}s", "Check the USB link; press E-stop if unsafe")
            if kind == "move" and s.state in ("run", "jog") and now - last_change > stall:
                raise StallError(f"No position change for {stall:g}s while moving",
                                 "Check motor drivers, belts and endstops")
            if kind == "home" and now - t0 > 180:
                raise MotionTimeout("Homing did not finish within 180 s", "Check endstops")
            await asyncio.sleep(0.03)

    async def _exec_line(self, line: str, wait: bool = True) -> None:
        await self._send(line)
        if wait:
            await self._await_idle("move")

    # ------------------------------------------------------------ interface
    async def read_settings(self) -> dict[int, str]:
        await self._send(gcode.settings_dump(), timeout=5)
        self._apply(settings_warnings=settings_warnings(self.settings, self.machine.homing.enabled))
        return dict(self.settings)

    async def write_setting(self, number: int, value: str) -> None:
        await self._send(gcode.write_setting(number, value), timeout=5)
        await self.read_settings()

    async def home(self) -> None:
        if not self.machine.homing.enabled:
            raise MotionError("Homing is disabled in machine.yaml", "Set homing.enabled: true")
        self._apply(state="home")
        await self._send(gcode.home(self.machine.homing.command), timeout=180)
        await self._await_idle("home")
        self._apply(homed=True)
        await self._send(gcode.init_modal(), timeout=5)

    async def unlock(self) -> None:
        await self._send(gcode.unlock(), timeout=5)
        await self._send(gcode.init_modal(), timeout=5)
        self._apply(last_error=None)

    async def jog(self, axis: str, distance: float, feed: float) -> None:
        await self._send(gcode.jog(axis, distance, feed), timeout=5)

    async def jog_cancel(self) -> None:
        self._write_rt(b"\x85")

    async def move_abs(self, x: Optional[float] = None, y: Optional[float] = None, z: Optional[float] = None,
                       feed: float = 1000.0, wait: bool = True) -> None:
        await self._exec_line(gcode.move_abs(x, y, z, feed), wait=wait)

    async def dwell(self, seconds: float) -> None:
        await self._exec_line(gcode.dwell(seconds), wait=True)

    async def feed_hold(self) -> None:
        self._write_rt(b"!")

    async def resume(self) -> None:
        self._write_rt(b"~")

    async def soft_reset(self) -> None:
        self._reset_seq += 1
        moving = self._state.state in ("run", "jog", "home")
        self._write_rt(b"\x18")
        self._fail_pending(MotionAborted("Controller was reset"))
        if moving:
            self._apply(homed=False)

    async def send_raw(self, line: str) -> list[str]:
        line = line.strip()
        if not line:
            return []
        rt = {"?": b"?", "!": b"!", "~": b"~", "\\x18": b"\x18", "\\x85": b"\x85"}
        if line in rt:
            if line == "\\x18":
                await self.soft_reset()
            else:
                self._write_rt(rt[line])
            return [self._last_status_line] if line == "?" else ["(real-time command sent)"]
        lines = await self._send(line, timeout=10)
        return lines + ["ok"]
