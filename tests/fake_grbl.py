"""A tiny fake GRBL 1.1 board on a pseudo-terminal, to exercise the real serial driver (Linux/macOS)."""
import os
import re
import threading
import time


class FakeGrbl:
    def __init__(self, boot_delay=0.3, homing=True, banner_on_open=True):
        self.master, self.slave = os.openpty()
        self.path = os.ttyname(self.slave)
        self.pos = {"x": 0.0, "y": 0.0, "z": 0.0}
        self.target = dict(self.pos)
        self.feed = 0.0
        self.state = "Alarm" if homing else "Idle"
        self.homing = homing
        self.log = []
        self.spindle = 0
        self.boot_delay = boot_delay
        self._stop = threading.Event()
        self._buf = b""
        self._hold = False
        self._lock = threading.Lock()
        self.banner_on_open = banner_on_open
        threading.Thread(target=self._reader, daemon=True).start()
        threading.Thread(target=self._mover, daemon=True).start()
        if banner_on_open:  # simulate the Arduino DTR auto-reset on port open
            threading.Timer(boot_delay, self._banner).start()

    def close(self):
        self._stop.set()
        for fd in (self.master, self.slave):
            try:
                os.close(fd)
            except OSError:
                pass

    def _w(self, text):
        try:
            os.write(self.master, text.encode())
        except OSError:
            pass

    def _banner(self):
        self._w("\r\nGrbl 1.1h ['$' for help]\r\n")
        if self.homing:
            self._w("[MSG:'$H'|'$X' to unlock]\r\n")

    def _status(self):
        p = self.pos
        st = "Hold:0" if self._hold and self.state == "Run" else self.state
        return f"<{st}|MPos:{p['x']:.3f},{p['y']:.3f},{p['z']:.3f}|FS:{self.feed:.0f},0>\r\n"

    def _reader(self):
        while not self._stop.is_set():
            try:
                data = os.read(self.master, 256)
            except OSError:
                return
            for b in data:
                ch = bytes([b])
                if ch == b"?":
                    self._w(self._status())
                elif ch == b"!":
                    if self.state == "Run":
                        self._hold = True
                elif ch == b"~":
                    self._hold = False
                elif ch == b"\x18":
                    with self._lock:
                        if self.state == "Run" and not self._hold:
                            self.state = "Alarm"
                            self.target = dict(self.pos)
                            self._w("ALARM:3\r\n")
                        self.target = dict(self.pos)
                        self._hold = False
                        if self.state == "Run":
                            self.state = "Idle"
                    self._banner()
                elif ch == b"\x85":
                    with self._lock:
                        self.target = dict(self.pos)
                        if self.state == "Jog":
                            self.state = "Idle"
                elif ch == b"\n":
                    line = self._buf.decode(errors="replace").strip()
                    self._buf = b""
                    if line:
                        self._line(line)
                elif ch != b"\r":
                    self._buf += ch

    def _line(self, line):
        self.log.append(line)
        u = line.upper()
        if u == "$$":
            for k, v in {13: 0, 20: 1, 22: 1, 100: 80, 130: 220}.items():
                self._w(f"${k}={v}\r\n")
            self._w("ok\r\n")
        elif u == "$H":
            if self.state == "Hold":
                self._w("error:8\r\n"); return
            self.state = "Home"
            def done():
                time.sleep(0.3)
                self.pos = {"x": 0.0, "y": 0.0, "z": 100.0}
                self.target = dict(self.pos)
                self.state = "Idle"
                self._w("ok\r\n")
            threading.Thread(target=done, daemon=True).start()
        elif u == "$X":
            if self.state == "Alarm":
                self.state = "Idle"
            self._w("ok\r\n")
        elif self.state == "Alarm" and not u.startswith("$"):
            self._w("error:9\r\n")
        elif u.startswith("$J=") or u.startswith("G53 G1") or u.startswith("G53 G0"):
            vals = {a.lower(): float(v) for a, v in re.findall(r"([XYZ])(-?\d+\.?\d*)", u)}
            f = re.search(r"F(\d+\.?\d*)", u)
            self.feed = float(f.group(1)) if f else 1000.0
            with self._lock:
                if u.startswith("$J="):
                    for k, v in vals.items():
                        self.target[k] = self.pos[k] + v
                    self.state = "Jog"
                else:
                    self.target.update(vals)
                    self.state = "Run"
            self._w("ok\r\n")
        elif u.startswith("M3"):
            self.spindle = int(re.search(r"S(\d+)", u).group(1)) if "S" in u else 0
            self._w("ok\r\n")
        elif u in ("M5", "M9", "M8", "M7") or u.startswith("G21") or u.startswith("G4"):
            if u == "M5":
                self.spindle = 0
            self._w("ok\r\n")
        else:
            self._w("error:20\r\n")

    def _mover(self):
        while not self._stop.is_set():
            time.sleep(0.02)
            with self._lock:
                if self.state in ("Run", "Jog") and not self._hold:
                    d = {k: self.target[k] - self.pos[k] for k in "xyz"}
                    dist = sum(v * v for v in d.values()) ** 0.5
                    step = max(self.feed, 1) / 60 * 0.02 * 60  # 60x faster than real, keeps tests quick
                    if dist <= step:
                        self.pos = dict(self.target)
                        self.state = "Idle"
                        self.feed = 0
                    else:
                        for k in "xyz":
                            self.pos[k] += d[k] / dist * step
