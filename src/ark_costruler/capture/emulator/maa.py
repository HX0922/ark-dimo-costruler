"""Optional MaaFramework (``maafw``) adapter delegating ADB discovery, capture, and touch to MAA.

When ``maafw`` is installed (``pip install maafw``), this backend reuses MaaFramework's
battle-tested ``Toolkit.find_adb_devices()`` and ``AdbController`` (including MumuExtras /
LDPlayer extras / Maatouch / Minitouch) without reimplementing ADB or touch protocols.
"""

from __future__ import annotations

import importlib.util
import json
import time
from typing import Any

from ark_costruler.capture.base import CaptureError
from ark_costruler.capture.emulator.base import EmulatorCaptureBackend
from ark_costruler.types import Frame, PlatformKind, TargetInfo


class MaaAdbCaptureBackend(EmulatorCaptureBackend):
    """Emulator capture & input backend powered by MaaFramework's ``AdbController``."""

    name = "maa"

    def __init__(
        self,
        *,
        adb_path: str | None = None,
        serial: str | None = None,
        instance_index: int = 0,
        config: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(instance_index=instance_index, serial=serial)
        self.adb_path = adb_path
        self.config = dict(config) if config else {}
        self._controller: Any = None
        self._address: str | None = serial

    @classmethod
    def is_available(cls) -> tuple[bool, str]:
        if importlib.util.find_spec("maa") is None:
            return False, "Optional `maafw` package not installed (`pip install maafw`)."
        return True, "MaaFramework (`maafw`) available for MAA-backed ADB capture & touch."

    @classmethod
    def discover_targets(cls) -> list[TargetInfo]:
        ok, _ = cls.is_available()
        if not ok:
            return []
        try:
            from maa.toolkit import Toolkit  # type: ignore[import-not-found]

            devices = Toolkit.find_adb_devices()
        except Exception:
            return []

        targets: list[TargetInfo] = []
        for idx, dev in enumerate(devices):
            addr = str(getattr(dev, "address", ""))
            name = str(getattr(dev, "name", f"MAA ADB Device {idx}"))
            adb_path = str(getattr(dev, "adb_path", ""))
            targets.append(
                TargetInfo(
                    target_id=f"maa:{addr or idx}",
                    title=f"{name} ({addr})" if addr else name,
                    platform=PlatformKind.EMULATOR,
                    backend_name=cls.name,
                    extra={
                        "instance_index": idx,
                        "serial": addr,
                        "adb_path": adb_path,
                        "config": getattr(dev, "config", None),
                    },
                )
            )
        return targets

    def start(self) -> None:
        ok, reason = self.is_available()
        if not ok:
            raise CaptureError(reason)

        from maa.controller import AdbController  # type: ignore[import-not-found]
        from maa.toolkit import Toolkit  # type: ignore[import-not-found]

        adb_path = self.adb_path
        address = self.serial
        cfg: dict[str, Any] = dict(self.config)

        if not adb_path or not address:
            devices = Toolkit.find_adb_devices()
            if not devices:
                raise CaptureError("MaaFramework Toolkit.find_adb_devices() found no running emulators.")
            chosen = None
            if address:
                for dev in devices:
                    if str(getattr(dev, "address", "")) == address:
                        chosen = dev
                        break
            if chosen is None:
                if 0 <= self.instance_index < len(devices):
                    chosen = devices[self.instance_index]
                else:
                    chosen = devices[0]

            adb_path = adb_path or str(getattr(chosen, "adb_path", ""))
            address = address or str(getattr(chosen, "address", ""))
            dev_cfg = getattr(chosen, "config", None)
            if isinstance(dev_cfg, dict) and not cfg:
                cfg = dict(dev_cfg)

        self._address = address
        controller = AdbController(
            adb_path=adb_path,
            address=address,
            config=cfg if isinstance(cfg, dict) else json.loads(str(cfg)),
        )
        job = controller.post_connection()
        job.wait()
        if not controller.connected:
            raise CaptureError(f"MaaFramework AdbController failed to connect to {address} ({adb_path}).")
        self._controller = controller

    def grab_frame(self) -> Frame | None:
        if self._controller is None:
            raise CaptureError("MaaAdbCaptureBackend is not started.")

        job = self._controller.post_screencap()
        job.wait()
        image = self._controller.cached_image
        if image is None:
            return None

        height, width = int(image.shape[0]), int(image.shape[1])
        # MaaFramework AdbController.cached_image returns BGR uint8 ndarray (OpenCV layout)
        return Frame(
            width=width,
            height=height,
            timestamp_s=time.perf_counter(),
            pixels=image,
            pixel_format="bgr",
            metadata={"backend": self.name, "serial": self._address},
        )

    def click(self, x: int, y: int) -> None:
        """Click via MaaFramework's active touch method (MumuExtras / Maatouch / Minitouch)."""
        if self._controller is None:
            raise CaptureError("MaaAdbCaptureBackend is not started.")
        self._controller.post_click(int(x), int(y)).wait()

    def swipe(self, x1: int, y1: int, x2: int, y2: int, *, duration_ms: int = 150) -> None:
        """Swipe via MaaFramework's active touch method."""
        if self._controller is None:
            raise CaptureError("MaaAdbCaptureBackend is not started.")
        self._controller.post_swipe(int(x1), int(y1), int(x2), int(y2), int(duration_ms)).wait()

    def stop(self) -> None:
        self._controller = None
