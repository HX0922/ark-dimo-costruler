"""Official Arknights PC Client capture backends (Window locator, WGC/DXGI, Win32 BitBlt)."""

from ark_costruler.capture.pc.bitblt import BitBltCaptureBackend
from ark_costruler.capture.pc.dxgi import DxgiCaptureBackend
from ark_costruler.capture.pc.wgc import WgcCaptureBackend
from ark_costruler.capture.pc.window import PCWindowInfo, PCWindowLocator

__all__ = [
    "BitBltCaptureBackend",
    "DxgiCaptureBackend",
    "PCWindowInfo",
    "PCWindowLocator",
    "WgcCaptureBackend",
]
