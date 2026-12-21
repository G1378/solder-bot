"""All G-code generation lives here (no string formatting elsewhere)."""
from __future__ import annotations

import math


def fmt(v: float, places: int = 3) -> str:
    """Format a number compactly (no trailing zeros, no '-0')."""
    s = f"{v:.{places}f}".rstrip("0").rstrip(".")
    return "0" if s in ("", "-0") else s


def init_modal() -> str:
    """Millimetres, absolute distance, feed per minute."""
    return "G21 G90 G94"


def home(command: str = "$H") -> str:
    return command


def unlock() -> str:
    return "$X"


def settings_dump() -> str:
    return "$$"


def write_setting(number: int, value: str) -> str:
    return f"${int(number)}={value}"


def move_abs(x: float | None = None, y: float | None = None, z: float | None = None,
             feed: float | None = None, rapid: bool = False) -> str:
    """Move in MACHINE coordinates (G53), independent of work offsets."""
    words = []
    for letter, v in (("X", x), ("Y", y), ("Z", z)):
        if v is not None:
            words.append(f"{letter}{fmt(v)}")
    if not words:
        raise ValueError("move_abs needs at least one axis")
    if rapid:
        return "G53 G0 " + " ".join(words)
    if feed is None or feed <= 0:
        raise ValueError("move_abs needs a positive feed")
    return "G53 G1 " + " ".join(words) + f" F{fmt(feed)}"


def jog(axis: str, distance: float, feed: float) -> str:
    """GRBL 1.1 jog command (relative, mm)."""
    axis = axis.upper()
    if axis not in ("X", "Y", "Z"):
        raise ValueError(f"bad jog axis {axis!r}")
    if feed <= 0:
        raise ValueError("jog feed must be positive")
    return f"$J=G91 G21 {axis}{fmt(distance)} F{fmt(feed)}"


def dwell(seconds: float) -> str:
    """G4 dwell (seconds in GRBL and FluidNC)."""
    return f"G4 P{fmt(max(0.0, seconds))}"


def output(code: str) -> str:
    return code.strip()


def spindle(s_value: int) -> str:
    """Spindle PWM used as a tension actuator: M3 S<value>, M5 when zero."""
    return f"M3 S{int(s_value)}" if s_value > 0 else "M5"


def spindle_cmd(code: str, s_value: int) -> str:
    """Spin command such as 'M3 S500'."""
    return f"{code.strip()} S{int(s_value)}"


def axis_jog(letter: str, distance: float, feed: float) -> str:
    """Relative jog of an auxiliary axis (cancelled with the 0x85 jog-cancel byte)."""
    if feed <= 0:
        raise ValueError("feed must be positive")
    return f"$J=G91 G21 {letter.upper()}{fmt(distance)} F{fmt(feed)}"


def axis_move(letter: str, position: float, feed: float) -> str:
    """Absolute move of an auxiliary axis (for tension mode 'axis')."""
    return f"G90 G1 {letter.upper()}{fmt(position)} F{fmt(feed)}"


def circle_points(cx: float, cy: float, radius: float, segments: int = 16) -> list[tuple[float, float]]:
    """Points of a closed circle polygon starting just after (cx+r, cy) and ending on it."""
    pts = []
    for i in range(1, segments + 1):
        a = 2 * math.pi * i / segments
        pts.append((cx + radius * math.cos(a), cy + radius * math.sin(a)))
    return pts


def arc_cw_full(radius: float, feed: float) -> str:
    """Full clockwise circle starting at the current point, centre at -radius in X (work coords)."""
    return f"G2 I{fmt(-radius)} J0 F{fmt(feed)}"


# --------------------------------------------------------------------------- Marlin dialect
# Marlin takes ONE command per line, has no G53 / G94 / $-commands, and needs G91 ... G90 around
# a relative move. These builders are used by motion/marlin.py only.
def marlin_init_modal() -> list[str]:
    """Millimetres, absolute positioning (one command per line)."""
    return ["G21", "G90"]


def marlin_home(command: str = "G28") -> str:
    """Use the configured command unless it is a GRBL '$' command, which Marlin does not know."""
    cmd = (command or "").strip()
    return "G28" if not cmd or cmd.startswith("$") else cmd


def marlin_move_abs(x: float | None = None, y: float | None = None, z: float | None = None,
                    feed: float | None = None, rapid: bool = False) -> str:
    """Absolute move. After homing with no G92 / home offset, logical == machine coordinates."""
    words = []
    for letter, v in (("X", x), ("Y", y), ("Z", z)):
        if v is not None:
            words.append(f"{letter}{fmt(v)}")
    if not words:
        raise ValueError("move_abs needs at least one axis")
    if rapid:
        return "G0 " + " ".join(words)
    if feed is None or feed <= 0:
        raise ValueError("move_abs needs a positive feed")
    return "G1 " + " ".join(words) + f" F{fmt(feed)}"


def marlin_jog(axis: str, distance: float, feed: float) -> list[str]:
    """Relative move as three lines: G91, move, G90 (the caller must always send the last one)."""
    axis = axis.upper()
    if axis not in ("X", "Y", "Z"):
        raise ValueError(f"bad jog axis {axis!r}")
    if feed <= 0:
        raise ValueError("jog feed must be positive")
    return ["G91", f"G1 {axis}{fmt(distance)} F{fmt(feed)}", "G90"]


def marlin_axis_move(letter: str, position: float, feed: float) -> str:
    """Absolute move of the spare axis (Marlin's E axis) used as a wire puller."""
    return f"G1 {letter.upper()}{fmt(position)} F{fmt(feed)}"
