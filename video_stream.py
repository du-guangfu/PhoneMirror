"""Live screen feed for PhoneMirror.

`adb screencap` is fine for stills but a photo wallpaper produces a ~6 MB PNG,
so a frame costs 2.5 s. `adb screenrecord --output-format=h264` streams an
H.264 elementary stream instead: ~35 fps with a 0.5 s start-up on the same
device, because the encoder only ships the deltas.

Note that `--output-format` is undocumented in the help text of older
Android/Samsung builds even though it works, and a single session is capped at
180 s, so callers restart the session and accept a short gap.
"""

from __future__ import annotations

import subprocess
import time
from typing import Iterator

import av
import numpy as np

CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

# A single screenrecord session cannot exceed 180 s. Leave a margin so the
# restart happens before the device kills the recorder itself.
MAX_SESSION_SECONDS = 172


class StreamError(RuntimeError):
    pass


class H264Stream:
    """One screenrecord session decoded to RGB numpy frames."""

    def __init__(
        self,
        adb_path: str,
        serial: str,
        size: tuple[int, int],
        bitrate: str = "8M",
        time_limit: int = MAX_SESSION_SECONDS,
    ):
        self.adb_path = adb_path
        self.serial = serial
        self.size = size
        self.bitrate = bitrate
        self.time_limit = time_limit
        self.width = 0
        self.height = 0
        self._proc: subprocess.Popen | None = None
        self._ctx: av.CodecContext | None = None
        self.started_at = 0.0

    def start(self) -> None:
        cmd = [
            self.adb_path, "-s", self.serial, "exec-out", "screenrecord",
            "--output-format=h264",
            "--size", f"{self.size[0]}x{self.size[1]}",
            "--bit-rate", self.bitrate,
            "--time-limit", str(self.time_limit),
            "-",
        ]
        self._proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            creationflags=CREATE_NO_WINDOW,
        )
        self._ctx = av.CodecContext.create("h264", "r")
        self.started_at = time.monotonic()

    def frames(self) -> Iterator[np.ndarray]:
        """Yield RGB frames until the recorder exits or stop() is called."""
        if not self._proc or not self._ctx:
            raise StreamError("视频流尚未启动")
        proc = self._proc
        ctx = self._ctx
        while True:
            # read1 有多少取多少；用 read(32768) 会阻塞攒满 32KB 才返回，
            # 静态画面下编码器出得慢，首帧就要多等好几秒（实测 3.3s → 0.3s）。
            chunk = proc.stdout.read1(32768)
            if not chunk:
                return
            try:
                packets = ctx.parse(chunk)
            except Exception:
                # A corrupted chunk should not kill the whole session.
                continue
            for packet in packets:
                try:
                    decoded = ctx.decode(packet)
                except Exception:
                    ctx = av.CodecContext.create("h264", "r")
                    self._ctx = ctx
                    continue
                for frame in decoded:
                    self.width = frame.width
                    self.height = frame.height
                    yield frame.to_ndarray(format="rgb24")

    def stop(self) -> None:
        proc, self._proc = self._proc, None
        if not proc:
            return
        # Kill the remote recorder first: terminating adb.exe alone can leave
        # screenrecord running on the phone, holding the hardware encoder until
        # its own 180 s cap expires. Match the process name only -- `pkill -f
        # screenrecord` also matches the shell that runs it and kills itself.
        try:
            subprocess.run(
                [self.adb_path, "-s", self.serial, "shell", "pkill screenrecord"],
                capture_output=True,
                timeout=6,
                creationflags=CREATE_NO_WINDOW,
            )
        except Exception:
            pass
        if proc.poll() is None:
            try:
                proc.terminate()
            except OSError:
                pass
            try:
                proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                try:
                    proc.kill()
                except OSError:
                    pass

    @property
    def running(self) -> bool:
        return self._proc is not None and self._proc.poll() is None
