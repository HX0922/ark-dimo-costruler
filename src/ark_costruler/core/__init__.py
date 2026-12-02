"""Core recognition, calibration, and runtime engine package (platform-agnostic)."""

from ark_costruler.core.calibration import CalibrationResult, SelfCalibrator
from ark_costruler.core.clock import OrangeClock
from ark_costruler.core.direction import DirectionStateMachine
from ark_costruler.core.engine import RulerEngine, RulerSnapshot
from ark_costruler.core.frontend import extract_candidates, extract_runs
from ark_costruler.core.fusion import DualSourceFuser, FusionResult
from ark_costruler.core.lut import SealBarLUT, build_nominal_lut, is_native_resolution
from ark_costruler.core.solver import MonotonicSolver
from ark_costruler.core.subpixel import CursorSubpixelReading, CursorSubpixelTracker

__all__ = [
    "CalibrationResult",
    "CursorSubpixelReading",
    "CursorSubpixelTracker",
    "DirectionStateMachine",
    "DualSourceFuser",
    "FusionResult",
    "MonotonicSolver",
    "OrangeClock",
    "RulerEngine",
    "RulerSnapshot",
    "SealBarLUT",
    "SelfCalibrator",
    "build_nominal_lut",
    "extract_candidates",
    "extract_runs",
    "is_native_resolution",
]
