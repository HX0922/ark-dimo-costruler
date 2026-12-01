"""Fast pixel buffer helpers for Android Emulator capture backends.

Uses NumPy when installed for high-FPS vertical flips and buffer views, and falls
back transparently to pure Python 3.12 standard library for zero-dependency tests.
"""

from __future__ import annotations

import struct
from typing import Any

try:
    import numpy as _np
except ImportError:  # pragma: no cover - pure stdlib fallback
    _np = None

# Android SurfaceFlinger / screencap PixelFormat enum constants
ANDROID_PIXEL_FORMAT_MAP: dict[int, tuple[str, int]] = {
    1: ("rgba", 4),  # PIXEL_FORMAT_RGBA_8888
    2: ("rgba", 4),  # PIXEL_FORMAT_RGBX_8888
    3: ("rgb", 3),   # PIXEL_FORMAT_RGB_888
    5: ("bgra", 4),  # PIXEL_FORMAT_BGRA_8888
}


def has_numpy() -> bool:
    """Return True if NumPy is importable in the current environment."""
    return _np is not None


def flip_vertical(
    buffer: bytes | bytearray | memoryview,
    width: int,
    height: int,
    channels: int,
    *,
    use_numpy: bool = True,
    copy: bool = True,
) -> Any:
    """Flip a bottom-up packed pixel buffer into top-down layout.

    When NumPy is available (and ``use_numpy=True``):
    - ``copy=False`` returns a zero-copy reversed view ``arr[::-1]`` (~0.015 ms at 2K),
      ideal for real-time 60Hz+ tracking where rows are sampled immediately.
    - ``copy=True`` returns an independent contiguous ``ndarray``.
    Without NumPy, returns top-down ``bytes``.
    """
    if width <= 0 or height <= 0 or channels <= 0:
        raise ValueError(f"Invalid image dimensions: {width}x{height}x{channels}")
    expected = width * height * channels
    view = memoryview(buffer)
    if len(view) < expected:
        raise ValueError(f"Pixel buffer too small: got {len(view)} bytes, need {expected}")

    if use_numpy and _np is not None:
        arr = _np.frombuffer(view[:expected], dtype=_np.uint8).reshape((height, width, channels))
        flipped = arr[::-1]
        return _np.ascontiguousarray(flipped) if copy else flipped

    stride = width * channels
    out = bytearray(expected)
    for dst_y in range(height):
        src_y = height - 1 - dst_y
        src_off = src_y * stride
        dst_off = dst_y * stride
        out[dst_off : dst_off + stride] = view[src_off : src_off + stride]
    return bytes(out)


def wrap_top_down_buffer(
    buffer: bytes | bytearray | memoryview,
    width: int,
    height: int,
    channels: int,
    *,
    use_numpy: bool = True,
) -> Any:
    """Wrap a top-down packed pixel buffer as a NumPy ndarray (copied) or raw ``bytes``."""
    if width <= 0 or height <= 0 or channels <= 0:
        raise ValueError(f"Invalid image dimensions: {width}x{height}x{channels}")
    expected = width * height * channels
    view = memoryview(buffer)
    if len(view) < expected:
        raise ValueError(f"Pixel buffer too small: got {len(view)} bytes, need {expected}")

    if use_numpy and _np is not None:
        arr = _np.frombuffer(view[:expected], dtype=_np.uint8).reshape((height, width, channels))
        return arr.copy()
    return bytes(view[:expected])


def parse_adb_raw_screencap(raw_data: bytes | bytearray | memoryview) -> tuple[int, int, str, bytes]:
    """Parse uncompressed output of ``adb exec-out screencap``.

    Supports both:
    - Android API <= 25 (12-byte header: ``width, height, format``)
    - Android API >= 26 (16-byte header: ``width, height, format, colorspace``)

    Returns ``(width, height, pixel_format, pixel_bytes)`` in top-down layout.
    Raises ``ValueError`` if the header or payload size does not match a known format.
    """
    view = memoryview(raw_data)
    if len(view) < 16:
        raise ValueError(f"Raw screencap payload too short ({len(view)} bytes).")

    width, height, fmt_code = struct.unpack_from("<III", view, 0)
    if width <= 0 or height <= 0 or width > 16384 or height > 16384:
        raise ValueError(f"Invalid raw screencap dimensions: {width}x{height}")

    fmt_info = ANDROID_PIXEL_FORMAT_MAP.get(fmt_code)
    if fmt_info is None:
        raise ValueError(f"Unsupported Android screencap pixel format code: {fmt_code}")

    pixel_format, bpp = fmt_info
    expected_pixels = width * height * bpp

    # Android 8+ (API 26+) appends a 4-byte colorspace field (16-byte header total).
    if len(view) == 16 + expected_pixels:
        return width, height, pixel_format, bytes(view[16 : 16 + expected_pixels])
    if len(view) == 12 + expected_pixels:
        return width, height, pixel_format, bytes(view[12 : 12 + expected_pixels])

    raise ValueError(
        f"Raw screencap byte length mismatch: got {len(view)}, expected "
        f"{12 + expected_pixels} (v1) or {16 + expected_pixels} (v2) for {width}x{height}@{bpp}bpp."
    )
