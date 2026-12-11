"""Android Emulator capture backends (MuMu 12 IPC, LDPlayer, generic ADB)."""

from ark_costruler.capture.emulator.adb import AdbCaptureBackend
from ark_costruler.capture.emulator.adb_roi import AdbRoiCaptureBackend
from ark_costruler.capture.emulator.base import EmulatorCaptureBackend
from ark_costruler.capture.emulator.discovery import (
    find_mumu_install_dirs,
    resolve_mumu_dll_candidates,
    resolve_mumu_manager_exe,
)
from ark_costruler.capture.emulator.ldplayer import LDPlayerCaptureBackend
from ark_costruler.capture.emulator.maa import MaaAdbCaptureBackend
from ark_costruler.capture.emulator.mumu import MuMuCaptureBackend, parse_mumu_manager_info
from ark_costruler.capture.emulator.roi_probe import RoiProbeReport, probe_frame_rois

__all__ = [
    "AdbCaptureBackend",
    "AdbRoiCaptureBackend",
    "EmulatorCaptureBackend",
    "LDPlayerCaptureBackend",
    "MaaAdbCaptureBackend",
    "MuMuCaptureBackend",
    "RoiProbeReport",
    "find_mumu_install_dirs",
    "parse_mumu_manager_info",
    "probe_frame_rois",
    "resolve_mumu_dll_candidates",
    "resolve_mumu_manager_exe",
]
