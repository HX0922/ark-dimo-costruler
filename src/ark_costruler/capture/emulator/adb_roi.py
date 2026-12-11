"""Low-latency resident ADB ROI scanline streaming backend (native internal emulator resolution).

Works identically on macOS (MuMuPlayer Pro), Windows, and Linux:
- Primary mode (``dex_stream``): pushes ``ark_roi_server.dex`` to ``/data/local/tmp/``,
  runs a resident ``app_process / ArkRoiServer`` daemon inside Android that mirrors Display 0
  at true native internal resolution (e.g. 2560x1440) regardless of host window size/sidebars,
  and streams ONLY the 3-4 requested horizontal RGB scanlines (~6.2 KB/frame) over an
  ``adb forward`` abstract local socket at 60-90 FPS.
- Fallback mode (``raw_screencap``): when ``ark_roi_server.dex`` is unavailable or
  ``app_process`` fails, streams uncompressed ``adb exec-out screencap`` (no PNG encoding)
  and slices only the requested ROI rows.
"""

from __future__ import annotations

import os
import shutil
import socket
import struct
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Sequence

from ark_costruler.capture.base import CaptureError
from ark_costruler.capture.emulator.base import EmulatorCaptureBackend
from ark_costruler.capture.emulator.discovery import resolve_adb_executable
from ark_costruler.capture.emulator.pixels import parse_adb_raw_screencap
from ark_costruler.types import Frame, PlatformKind, RGBPixel, Rect, TargetInfo

PACKET_MAGIC = b"ARKR"
PROTOCOL_VERSION = 1
HEADER_STRUCT = struct.Struct(">4sHHIIQqI")  # 36 bytes
REMOTE_DEX_PATH = "/data/local/tmp/ark_roi_server.dex"
COMMON_EMULATOR_ADB_PORTS: tuple[int, ...] = (16384, 7555, 5555)


def find_roi_dex(explicit_path: str | Path | None = None) -> Path | None:
    """Locate precompiled ``ark_roi_server.dex`` across env vars, frozen bundles, and repo."""
    candidates: list[Path] = []
    if explicit_path:
        candidates.append(Path(explicit_path))

    env_path = os.environ.get("ARK_ROI_DEX")
    if env_path:
        candidates.append(Path(env_path))

    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        mp = Path(meipass)
        candidates.extend(
            [
                mp / "native" / "android" / "ark_roi_server.dex",
                mp / "ark_roi_server.dex",
            ]
        )

    if getattr(sys, "frozen", False):
        exe_dir = Path(sys.executable).resolve().parent
        candidates.extend(
            [
                exe_dir / "native" / "android" / "ark_roi_server.dex",
                exe_dir.parent / "Resources" / "native" / "android" / "ark_roi_server.dex",
                exe_dir.parent / "Frameworks" / "native" / "android" / "ark_roi_server.dex",
            ]
        )

    here = Path(__file__).resolve()
    repo_root = here.parents[4] if len(here.parents) > 4 else here.parent
    candidates.extend(
        [
            here.parent / "ark_roi_server.dex",
            repo_root / "build" / "android" / "ark_roi_server.dex",
            repo_root / "native" / "android" / "ark_roi_server.dex",
        ]
    )

    for path in candidates:
        if path.is_file():
            return path
    return None


def resolve_cross_platform_adb(explicit_path: str | None = None) -> str | None:
    """Resolve ``adb`` across PATH, Windows emulator installs, and macOS MuMuPlayer Pro / SDK."""
    found = resolve_adb_executable(explicit_path)
    if found:
        return found

    if sys.platform == "darwin":
        home = Path.home()
        mac_candidates = [
            Path("/opt/homebrew/bin/adb"),
            Path("/usr/local/bin/adb"),
            home / "Library" / "Android" / "sdk" / "platform-tools" / "adb",
            Path("/Applications/MuMuPlayer.app/Contents/MacOS/MuMuEmulator.app/Contents/MacOS/tools/adb"),
            Path("/Applications/MuMuPlayerPro.app/Contents/MacOS/MuMuEmulator.app/Contents/MacOS/tools/adb"),
            Path("/Applications/MuMuPlayer.app/Contents/MacOS/tools/adb"),
            Path("/Applications/MuMuPlayerPro.app/Contents/MacOS/tools/adb"),
        ]
        for p in mac_candidates:
            if p.is_file():
                return str(p)
        # Fallback glob inside /Applications/MuMuPlayer*.app for versioned layouts
        apps = Path("/Applications")
        if apps.is_dir():
            for app in apps.glob("MuMuPlayer*.app"):
                for adb_hit in app.rglob("adb"):
                    if adb_hit.is_file() and os.access(adb_hit, os.X_OK):
                        return str(adb_hit)

    return shutil.which("adb")


def _recv_exact(sock: socket.socket, n: int) -> bytes:
    chunks = bytearray()
    while len(chunks) < n:
        part = sock.recv(n - len(chunks))
        if not part:
            raise EOFError("ADB ROI stream closed by remote daemon.")
        chunks.extend(part)
    return bytes(chunks)


def decode_roi_packet(
    header_bytes: bytes,
    payload: bytes,
    rois: Sequence[Rect],
) -> tuple[int, int, int, int, dict[Rect, list[RGBPixel]]]:
    """Decode one 36-byte header + packed RGB payload into ``(w, h, seq, android_ns, rows_by_roi)``."""
    magic, version, roi_count, width, height, seq, android_ns, payload_bytes = HEADER_STRUCT.unpack(
        header_bytes
    )
    if magic != PACKET_MAGIC:
        raise ValueError(f"Invalid ADB ROI packet magic: {magic!r}")
    if version != PROTOCOL_VERSION:
        raise ValueError(f"Unsupported ADB ROI protocol version: {version}")
    if roi_count != len(rois):
        raise ValueError(f"ROI count mismatch: packet={roi_count}, expected={len(rois)}")
    expected_bytes = sum(max(0, r.width) * 3 for r in rois)
    if payload_bytes != expected_bytes or len(payload) != expected_bytes:
        raise ValueError(
            f"ROI payload size mismatch: header={payload_bytes}, actual={len(payload)}, expected={expected_bytes}"
        )

    rows_by_roi: dict[Rect, list[RGBPixel]] = {}
    mv = memoryview(payload)
    offset = 0
    for roi in rois:
        w = max(0, roi.width)
        end = offset + w * 3
        row_mv = mv[offset:end]
        rows_by_roi[roi] = [
            (row_mv[i], row_mv[i + 1], row_mv[i + 2]) for i in range(0, w * 3, 3)
        ]
        offset = end

    return int(width), int(height), int(seq), int(android_ns), rows_by_roi


def _slice_raw_rgba_rois(
    raw_bytes: bytes,
    rois: Sequence[Rect],
) -> tuple[int, int, dict[Rect, list[RGBPixel]]]:
    """Extract only configured ROI scanlines from an uncompressed ``adb exec-out screencap`` buffer."""
    width, height, pixel_format, pixel_bytes = parse_adb_raw_screencap(raw_bytes)
    bpp = 3 if pixel_format == "rgb" else 4
    is_bgra = pixel_format == "bgra"
    mv = memoryview(pixel_bytes)
    stride = width * bpp
    rows_by_roi: dict[Rect, list[RGBPixel]] = {}
    for roi in rois:
        cy = roi.center_y
        w = max(0, roi.width)
        if cy < 0 or cy >= height or w == 0:
            rows_by_roi[roi] = []
            continue
        row_base = cy * stride
        out: list[RGBPixel] = []
        for col in range(w):
            px = roi.x + col
            if 0 <= px < width:
                off = row_base + px * bpp
                if is_bgra:
                    out.append((mv[off + 2], mv[off + 1], mv[off]))
                else:
                    out.append((mv[off], mv[off + 1], mv[off + 2]))
            else:
                out.append((0, 0, 0))
        rows_by_roi[roi] = out
    return width, height, rows_by_roi


def _pick_free_tcp_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


class AdbRoiCaptureBackend(EmulatorCaptureBackend):
    """High-FPS resident ADB ROI scanline backend capturing true native emulator resolution.

    Delivers ~6.2 KB/frame lossless RGB scanlines directly from Android Display 0 via
    ``ArkRoiServer`` (``app_process``), completely independent of macOS/Windows emulator
    window size, sidebars, minimization, or Retina scaling.
    """

    name = "adb_roi"
    platform = PlatformKind.EMULATOR

    def __init__(
        self,
        *,
        serial: str | None = None,
        adb_path: str | None = None,
        rois: Sequence[Rect] = (),
        target_fps: int = 60,
        dex_path: str | Path | None = None,
        fallback_to_raw_screencap: bool = True,
        force_raw_screencap: bool = False,
    ) -> None:
        super().__init__(serial=serial)
        self.adb_path = adb_path
        self.rois = tuple(dict.fromkeys(rois))
        self.target_fps = max(1, min(120, int(target_fps)))
        self.dex_path = Path(dex_path) if dex_path else None
        self.fallback_to_raw_screencap = bool(fallback_to_raw_screencap)
        self.force_raw_screencap = bool(force_raw_screencap)

        self._resolved_adb: str | None = None
        self._active_serial: str | None = serial
        self._mode: str = "adb_roi"
        self._fallback_reason: str = ""

        # Resident dex_stream state
        self._proc: subprocess.Popen[bytes] | None = None
        self._sock: socket.socket | None = None
        self._local_port: int | None = None
        self._socket_name: str | None = None
        self._rx_thread: threading.Thread | None = None
        self._stop_event = threading.Event()
        self._lock = threading.Lock()
        self._latest_frame: Frame | None = None
        self._rx_error: str | None = None
        self._frames_received: int = 0
        self._started: bool = False

    @property
    def active_mode_label(self) -> str:
        return self._mode

    @property
    def fallback_reason(self) -> str:
        return self._fallback_reason

    @classmethod
    def is_available(cls) -> tuple[bool, str]:
        adb = resolve_cross_platform_adb()
        if adb is None:
            return False, "`adb` binary not found in PATH or emulator installs."
        dex = find_roi_dex()
        if dex is not None:
            return True, f"ADB resident ROI stream ready ({adb}, dex={dex.name})."
        return True, f"ADB raw-ROI fallback ready ({adb}; build ark_roi_server.dex for 60Hz+ stream)."

    @classmethod
    def discover_targets(cls) -> list[TargetInfo]:
        adb = resolve_cross_platform_adb()
        if adb is None:
            return []
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        try:
            out = subprocess.check_output(
                [adb, "devices"],
                text=True,
                timeout=3,
                creationflags=creationflags,
            )
        except (OSError, subprocess.SubprocessError):
            return []

        targets: list[TargetInfo] = []
        for line in out.splitlines()[1:]:
            parts = line.strip().split()
            if len(parts) >= 2 and parts[1] == "device":
                serial = parts[0]
                targets.append(
                    TargetInfo(
                        target_id=f"adb_roi:{serial}",
                        title=f"ADB ROI Stream ({serial})",
                        platform=PlatformKind.EMULATOR,
                        backend_name=cls.name,
                        extra={"serial": serial},
                    )
                )
        return targets

    def _adb_base_cmd(self) -> list[str]:
        assert self._resolved_adb is not None
        cmd = [self._resolved_adb]
        if self._active_serial:
            cmd.extend(["-s", self._active_serial])
        return cmd

    def _run_adb(self, args: Sequence[str], *, timeout: float = 5.0) -> subprocess.CompletedProcess[bytes]:
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        return subprocess.run(
            [*self._adb_base_cmd(), *args],
            capture_output=True,
            timeout=timeout,
            creationflags=creationflags,
        )

    def _resolve_device_serial(self) -> str:
        if self.serial:
            return self.serial
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        assert self._resolved_adb is not None

        def _list_online() -> list[str]:
            proc = subprocess.run(
                [self._resolved_adb, "devices"],
                capture_output=True,
                text=True,
                timeout=3,
                creationflags=creationflags,
            )
            found: list[str] = []
            for line in (proc.stdout or "").splitlines()[1:]:
                parts = line.strip().split()
                if len(parts) >= 2 and parts[1] == "device":
                    found.append(parts[0])
            return found

        online = _list_online()
        if online:
            return online[0]

        # Auto-connect common MuMuPlayer Pro / emulator localhost ADB ports
        for port in COMMON_EMULATOR_ADB_PORTS:
            addr = f"127.0.0.1:{port}"
            try:
                subprocess.run(
                    [self._resolved_adb, "connect", addr],
                    capture_output=True,
                    timeout=1.5,
                    creationflags=creationflags,
                )
            except (OSError, subprocess.SubprocessError):
                continue
            online = _list_online()
            if online:
                return online[0]

        raise CaptureError(
            "No online ADB emulator found (checked `adb devices` and ports 16384/7555/5555). "
            "Pass --serial 127.0.0.1:<port>."
        )

    def _build_roi_frame(
        self,
        width: int,
        height: int,
        rows_by_roi: dict[Rect, list[RGBPixel]],
        *,
        timestamp_s: float,
        capture_mode: str,
        seq: int = 0,
        android_ns: int = 0,
        payload_bytes: int = 0,
    ) -> Frame:
        def _sampler(roi: Rect, table: dict[Rect, list[RGBPixel]] = rows_by_roi) -> Sequence[RGBPixel]:
            return table.get(roi, ())

        return Frame(
            width=width,
            height=height,
            timestamp_s=timestamp_s,
            pixel_format="callable",
            row_sampler=_sampler,
            metadata={
                "backend": self.name,
                "capture_mode": capture_mode,
                "serial": self._active_serial,
                "frame_seq": seq,
                "android_ns": android_ns,
                "payload_bytes": payload_bytes,
            },
        )

    def _rx_loop(self, sock: socket.socket) -> None:
        try:
            while not self._stop_event.is_set():
                header = _recv_exact(sock, HEADER_STRUCT.size)
                payload_len = HEADER_STRUCT.unpack(header)[7]
                payload = _recv_exact(sock, payload_len) if payload_len > 0 else b""
                host_ts = time.perf_counter()
                w, h, seq, android_ns, rows_by_roi = decode_roi_packet(header, payload, self.rois)
                frame = self._build_roi_frame(
                    w,
                    h,
                    rows_by_roi,
                    timestamp_s=host_ts,
                    capture_mode="adb_roi_dex",
                    seq=seq,
                    android_ns=android_ns,
                    payload_bytes=payload_len,
                )
                with self._lock:
                    self._latest_frame = frame
                    self._frames_received += 1
        except Exception as exc:
            if not self._stop_event.is_set():
                with self._lock:
                    self._rx_error = str(exc)

    def _start_dex_stream(self, dex_path: Path) -> None:
        if not self.rois:
            raise CaptureError("AdbRoiCaptureBackend requires at least one ROI for dex_stream mode.")

        push = self._run_adb(["push", str(dex_path), REMOTE_DEX_PATH], timeout=8.0)
        if push.returncode != 0:
            err = (push.stderr or push.stdout or b"").decode("utf-8", errors="replace").strip()
            raise CaptureError(f"adb push {dex_path.name} failed: {err}")

        local_port = _pick_free_tcp_port()
        sock_name = f"ark_roi_{os.getpid()}_{local_port}"
        fwd = self._run_adb(["forward", f"tcp:{local_port}", f"localabstract:{sock_name}"], timeout=5.0)
        if fwd.returncode != 0:
            err = (fwd.stderr or fwd.stdout or b"").decode("utf-8", errors="replace").strip()
            raise CaptureError(f"adb forward failed: {err}")

        roi_args = [f"{r.x},{r.center_y},{r.width}" for r in self.rois]
        remote_cmd = (
            f"CLASSPATH={REMOTE_DEX_PATH} app_process / ArkRoiServer "
            f"{sock_name} {self.target_fps} {' '.join(roi_args)}"
        )
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        proc = subprocess.Popen(
            [*self._adb_base_cmd(), "shell", remote_cmd],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            creationflags=creationflags,
        )

        self._local_port = local_port
        self._socket_name = sock_name
        self._proc = proc

        # Wait briefly for LocalServerSocket to start accepting connections
        deadline = time.perf_counter() + 3.5
        connected_sock: socket.socket | None = None
        last_err: Exception | None = None
        while time.perf_counter() < deadline:
            if proc.poll() is not None:
                err_out = b""
                if proc.stderr is not None:
                    try:
                        err_out = proc.stderr.read()
                    except Exception:
                        pass
                raise CaptureError(
                    f"ArkRoiServer exited prematurely (code={proc.returncode}): "
                    f"{err_out.decode('utf-8', errors='replace').strip()}"
                )
            try:
                s = socket.create_connection(("127.0.0.1", local_port), timeout=0.5)
                s.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                s.settimeout(2.0)
                # Verify the server stays connected and actually accepted (adb forward accepts early)
                connected_sock = s
                break
            except OSError as exc:
                last_err = exc
                time.sleep(0.05)

        if connected_sock is None:
            raise CaptureError(f"Timed out connecting to ArkRoiServer socket: {last_err}")

        self._sock = connected_sock
        self._stop_event.clear()
        with self._lock:
            self._latest_frame = None
            self._rx_error = None
            self._frames_received = 0

        self._rx_thread = threading.Thread(
            target=self._rx_loop,
            args=(connected_sock,),
            name="ark-adb-roi-rx",
            daemon=True,
        )
        self._rx_thread.start()

        # Wait up to 2.5s for the very first frame to confirm Display mirroring succeeded
        first_deadline = time.perf_counter() + 2.5
        while time.perf_counter() < first_deadline:
            with self._lock:
                if self._latest_frame is not None:
                    self._mode = "adb_roi"
                    return
                if self._rx_error is not None:
                    raise CaptureError(f"ArkRoiServer stream failed on startup: {self._rx_error}")
            time.sleep(0.015)

        raise CaptureError("ArkRoiServer connected but delivered no frames within 2.5s.")

    def _teardown_dex_stream(self) -> None:
        self._stop_event.set()
        if self._sock is not None:
            try:
                self._sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                self._sock.close()
            except OSError:
                pass
            self._sock = None

        if self._proc is not None:
            try:
                self._proc.terminate()
                self._proc.wait(timeout=1.0)
            except Exception:
                try:
                    self._proc.kill()
                except Exception:
                    pass
            self._proc = None

        if self._rx_thread is not None:
            self._rx_thread.join(timeout=1.0)
            self._rx_thread = None

        if self._local_port is not None and self._resolved_adb is not None:
            try:
                self._run_adb(["forward", "--remove", f"tcp:{self._local_port}"], timeout=2.0)
            except Exception:
                pass
        self._local_port = None
        self._socket_name = None

    def start(self) -> None:
        if self._started:
            self.stop()

        adb = resolve_cross_platform_adb(self.adb_path)
        if adb is None:
            raise CaptureError("`adb` executable not found. Install platform-tools or pass --adb-path.")
        self._resolved_adb = adb
        self._active_serial = self._resolve_device_serial()
        self._fallback_reason = ""

        dex = None if self.force_raw_screencap else find_roi_dex(self.dex_path)
        if dex is not None:
            try:
                self._start_dex_stream(dex)
                self._started = True
                return
            except Exception as exc:
                self._teardown_dex_stream()
                if not self.fallback_to_raw_screencap:
                    raise CaptureError(f"ADB ROI dex_stream failed: {exc}") from exc
                self._fallback_reason = str(exc)
        else:
            if not self.fallback_to_raw_screencap:
                raise CaptureError(
                    "ark_roi_server.dex not found. Build it with `python scripts/build_android_roi_dex.py`."
                )
            self._fallback_reason = "ark_roi_server.dex not found"

        self._mode = "adb_raw"
        self._started = True

    def _grab_raw_screencap(self) -> Frame | None:
        proc = self._run_adb(["exec-out", "screencap"], timeout=5.0)
        if proc.returncode != 0 or not proc.stdout:
            err = (proc.stderr or b"").decode("utf-8", errors="replace").strip()
            raise CaptureError(f"adb exec-out screencap failed: {err}")
        ts = time.perf_counter()
        raw = proc.stdout
        if self.rois:
            w, h, rows_by_roi = _slice_raw_rgba_rois(raw, self.rois)
            return self._build_roi_frame(
                w,
                h,
                rows_by_roi,
                timestamp_s=ts,
                capture_mode="adb_raw_screencap",
                payload_bytes=len(raw),
            )
        w, h, pixel_format, pixel_bytes = parse_adb_raw_screencap(raw)
        return Frame(
            width=w,
            height=h,
            timestamp_s=ts,
            pixels=pixel_bytes,
            pixel_format=pixel_format,
            metadata={
                "backend": self.name,
                "capture_mode": "adb_raw_full",
                "serial": self._active_serial,
            },
        )

    def grab_frame(self) -> Frame | None:
        if not self._started:
            raise CaptureError("AdbRoiCaptureBackend is not started.")

        if self._mode == "adb_raw":
            return self._grab_raw_screencap()

        with self._lock:
            if self._rx_error is not None:
                err = self._rx_error
                self._rx_error = None
                raise CaptureError(f"ADB ROI stream disconnected: {err}")
            return self._latest_frame

    def stop(self) -> None:
        self._teardown_dex_stream()
        with self._lock:
            self._latest_frame = None
            self._rx_error = None
        self._started = False

    def __del__(self) -> None:
        try:
            self.stop()
        except Exception:
            pass
