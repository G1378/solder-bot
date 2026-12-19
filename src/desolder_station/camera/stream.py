"""Optional OpenCV camera: capture thread, MJPEG stream and snapshots."""
from __future__ import annotations

import asyncio
import logging
import threading
import time
from typing import AsyncIterator, Optional

from ..config.schema import CameraConfig

log = logging.getLogger(__name__)


class CameraService:
    """Never raises: when OpenCV or the device is missing, `available` stays False."""

    def __init__(self, cfg: CameraConfig) -> None:
        self.cfg = cfg
        self.available = False
        self.error: Optional[str] = None
        self._frame: Optional[bytes] = None
        self._seq = 0
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None

    def start(self) -> None:
        if not self.cfg.enabled:
            self.error = "Camera disabled in machine.yaml"
            return
        try:
            import cv2  # noqa: F401
        except Exception:
            self.error = "opencv-python-headless is not installed (pip install '.[camera]')"
            log.info(self.error)
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="camera", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=2)
        self.available = False

    def _run(self) -> None:
        import cv2

        cap = cv2.VideoCapture(self.cfg.device)
        if not cap.isOpened():
            self.error = f"Camera device {self.cfg.device!r} could not be opened"
            log.warning(self.error)
            return
        cap.set(cv2.CAP_PROP_FRAME_WIDTH, self.cfg.width)
        cap.set(cv2.CAP_PROP_FRAME_HEIGHT, self.cfg.height)
        cap.set(cv2.CAP_PROP_FPS, self.cfg.fps)
        self.available, self.error = True, None
        period = 1.0 / self.cfg.fps
        while not self._stop.is_set():
            t0 = time.monotonic()
            ok, frame = cap.read()
            if not ok:
                self.available, self.error = False, "Camera stopped delivering frames"
                time.sleep(1)
                continue
            self.available = True
            ok, buf = cv2.imencode(".jpg", frame, [int(cv2.IMWRITE_JPEG_QUALITY), 80])
            if ok:
                self._frame = buf.tobytes()
                self._seq += 1
            time.sleep(max(0.0, period - (time.monotonic() - t0)))
        cap.release()

    def snapshot(self) -> Optional[bytes]:
        return self._frame if self.available else None

    async def mjpeg(self) -> AsyncIterator[bytes]:
        """Multipart MJPEG body generator."""
        last = -1
        while True:
            if self._seq != last and self._frame:
                last = self._seq
                f = self._frame
                yield b"--frame\r\nContent-Type: image/jpeg\r\nContent-Length: " + str(len(f)).encode() + b"\r\n\r\n" + f + b"\r\n"
            await asyncio.sleep(1.0 / max(1, self.cfg.fps))

    def to_dict(self) -> dict:
        return {"available": self.available, "error": self.error, "enabled": self.cfg.enabled}
