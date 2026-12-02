"""Pixel color classification and platform-agnostic ROI row extraction."""

from __future__ import annotations

from typing import Any

from ark_costruler.types import Frame, PixelRow, RGBPixel, Rect


def is_orange(pixel: RGBPixel) -> bool:
    """Return True if an RGB pixel matches the Arknights seal-bar warm orange color.

    Uses brightness-invariant chroma ratios (``b / r`` and ``(r - b) / r``) so that
    anti-aliased front-edge pixels keep the exact same classification across 1x running
    (R≈252), 0.2x detail veil (R≈185), and 50%-dimmed PAUSE (R≈126), preventing ±1px
    edge flicker on rapid pause/unpause 33ms frame-stepping.
    """
    r, g, b = pixel
    if r < 90:
        return False
    if b > int(r * 0.38):
        return False
    if (r - b) < max(50, int(r * 0.48)):
        return False
    if r <= g + max(15, int(r * 0.16)):
        return False
    # Typical seal orange has G around 22%-78% of R (excludes pure red and bright yellow-white).
    if g < int(r * 0.22) or g > int(r * 0.78):
        return False
    return True


def is_costbar_white(pixel: RGBPixel) -> bool:
    """Return True if an RGB pixel belongs to the bright white DP cost progress bar."""
    r, g, b = pixel
    return r >= 185 and g >= 185 and b >= 185 and max(r, g, b) - min(r, g, b) <= 35


def _reorder_channels(c0: int, c1: int, c2: int, pixel_format: str) -> RGBPixel:
    if pixel_format in ("bgr", "bgra"):
        return (int(c2), int(c1), int(c0))
    return (int(c0), int(c1), int(c2))


def extract_row_rgb(frame: Frame, roi: Rect) -> list[RGBPixel]:
    """Extract a horizontal scanline of RGB pixels from the vertical center of ``roi``.

    Works transparently with:
    1. ``frame.row_sampler`` (synthetic / mock replay frames)
    2. NumPy ``ndarray`` (H, W, 3|4)
    3. ``PIL.Image.Image``
    4. Raw ``bytes`` / ``bytearray`` / ``memoryview`` (RGB/BGR/RGBA/BGRA)
    """
    if frame.row_sampler is not None:
        return list(frame.row_sampler(roi))

    if frame.pixels is None:
        return []

    x0 = max(0, min(roi.x, frame.width))
    x1 = max(x0, min(roi.right, frame.width))
    y = max(0, min(roi.center_y, frame.height - 1))
    if x1 <= x0 or frame.height <= 0:
        return []

    pixels: Any = frame.pixels
    fmt = frame.pixel_format.lower()

    # Case 1: NumPy-like 3D array (supports .shape and 2D slicing)
    if hasattr(pixels, "shape") and hasattr(pixels, "tolist"):
        row_slice = pixels[y, x0:x1]
        raw_list = row_slice.tolist()
        if fmt in ("bgr", "bgra"):
            return [(int(p[2]), int(p[1]), int(p[0])) for p in raw_list]
        return [(int(p[0]), int(p[1]), int(p[2])) for p in raw_list]

    # Case 2: PIL Image
    if hasattr(pixels, "crop") and hasattr(pixels, "convert"):
        strip = pixels.crop((x0, y, x1, y + 1)).convert("RGB")
        return list(strip.getdata())

    # Case 3: Raw byte buffer
    if isinstance(pixels, (bytes, bytearray, memoryview)):
        bpp = 4 if fmt in ("rgba", "bgra") else 3
        stride = frame.width * bpp
        row_start = y * stride
        out: list[RGBPixel] = []
        for x in range(x0, x1):
            offset = row_start + x * bpp
            out.append(_reorder_channels(pixels[offset], pixels[offset + 1], pixels[offset + 2], fmt))
        return out

    raise TypeError(f"Unsupported Frame.pixels type: {type(pixels).__name__}")


def extract_patch_rgb(frame: Frame, roi: Rect) -> list[list[RGBPixel]]:
    """Extract a 2D RGB pixel patch ``[row][col]`` for ``roi`` without external dependencies.

    Returns an empty list for single-row ``row_sampler`` synthetic frames (where 2D glow
    rows above/below the seal bar are not present).
    """
    if frame.pixels is None or frame.width <= 0 or frame.height <= 0:
        return []

    x0 = max(0, min(roi.x, frame.width))
    x1 = max(x0, min(roi.right, frame.width))
    y0 = max(0, min(roi.y, frame.height))
    y1 = max(y0, min(roi.bottom, frame.height))
    if x1 <= x0 or y1 <= y0:
        return []

    pixels: Any = frame.pixels
    fmt = frame.pixel_format.lower()

    if hasattr(pixels, "shape") and hasattr(pixels, "tolist"):
        sub = pixels[y0:y1, x0:x1].tolist()
        if fmt in ("bgr", "bgra"):
            return [[(int(p[2]), int(p[1]), int(p[0])) for p in row] for row in sub]
        return [[(int(p[0]), int(p[1]), int(p[2])) for p in row] for row in sub]

    if hasattr(pixels, "crop") and hasattr(pixels, "convert"):
        patch = pixels.crop((x0, y0, x1, y1)).convert("RGB")
        flat = list(patch.getdata())
        w = x1 - x0
        return [flat[r * w : (r + 1) * w] for r in range(y1 - y0)]

    if isinstance(pixels, (bytes, bytearray, memoryview)):
        bpp = 4 if fmt in ("rgba", "bgra") else 3
        stride = frame.width * bpp
        rows: list[list[RGBPixel]] = []
        for y in range(y0, y1):
            row_start = y * stride
            row_out: list[RGBPixel] = []
            for x in range(x0, x1):
                off = row_start + x * bpp
                row_out.append(_reorder_channels(pixels[off], pixels[off + 1], pixels[off + 2], fmt))
            rows.append(row_out)
        return rows

    return []


def row_mean_brightness(row: PixelRow) -> float:
    """Compute average luma of an RGB scanline."""
    if not row:
        return 0.0
    total = sum(0.299 * r + 0.587 * g + 0.114 * b for r, g, b in row)
    return total / len(row)
