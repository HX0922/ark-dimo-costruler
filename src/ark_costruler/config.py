"""Configuration models and YAML profile loader."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from ark_costruler.types import PlatformKind, Rect, Resolution

DEFAULT_PROFILES_DIR = Path(__file__).resolve().parents[2] / "configs" / "profiles"


@dataclass(frozen=True, slots=True)
class LutConfig:
    native_full_px: int = 1108
    entry_offset: int = 541
    period_frames: int = 1200
    local_lut_path: str = "data/local_luts/default.json"
    builtin_lut_path: str | None = None


@dataclass(frozen=True, slots=True)
class SolverConfig:
    fill_gap_tol: int = 12
    scan_pad: int = 2
    armed_threshold_px: int = 930
    fall_drop_px: int = 16
    near_empty_px: int = 26
    confirm_advance: int = 8
    max_candidates: int = 4


@dataclass(frozen=True, slots=True)
class CaptureConfig:
    preferred_backends: tuple[str, ...] = ("replay",)
    target_hz: float = 60.0
    window_title_patterns: tuple[str, ...] = ("明日方舟", "Arknights")
    process_names: tuple[str, ...] = ("Arknights.exe",)
    crop_client_area: bool = True
    ui_scaler: float = 1.0


@dataclass(frozen=True, slots=True)
class ProfileConfig:
    name: str
    platform: PlatformKind
    description: str
    native_resolution: Resolution
    seal_bar_roi: Rect
    cost_bar_roi: Rect
    pause_indicator_roi: Rect
    battle_indicator_roi: Rect
    lut: LutConfig = field(default_factory=LutConfig)
    solver: SolverConfig = field(default_factory=SolverConfig)
    capture: CaptureConfig = field(default_factory=CaptureConfig)

    @property
    def is_1080p(self) -> bool:
        return self.native_resolution == Resolution(1920, 1080)

    @property
    def is_1440p(self) -> bool:
        return self.native_resolution == Resolution(2560, 1440)


def _parse_rect(data: dict[str, Any]) -> Rect:
    return Rect(
        x=int(data["x"]),
        y=int(data["y"]),
        width=int(data["width"]),
        height=int(data["height"]),
    )


def load_profile(path: str | Path) -> ProfileConfig:
    """Load a platform profile from a YAML file."""
    file_path = Path(path)
    raw = yaml.safe_load(file_path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError(f"Invalid profile YAML: {file_path}")

    res_raw = raw["native_resolution"]
    lut_raw = raw.get("lut", {})
    solver_raw = raw.get("solver", {})
    cap_raw = raw.get("capture", {})

    return ProfileConfig(
        name=str(raw["name"]),
        platform=PlatformKind(str(raw["platform"])),
        description=str(raw.get("description", "")),
        native_resolution=Resolution(width=int(res_raw["width"]), height=int(res_raw["height"])),
        seal_bar_roi=_parse_rect(raw["seal_bar_roi"]),
        cost_bar_roi=_parse_rect(raw["cost_bar_roi"]),
        pause_indicator_roi=_parse_rect(raw["pause_indicator_roi"]),
        battle_indicator_roi=_parse_rect(raw["battle_indicator_roi"]),
        lut=LutConfig(
            native_full_px=int(lut_raw.get("native_full_px", 1108)),
            entry_offset=int(lut_raw.get("entry_offset", 541)),
            period_frames=int(lut_raw.get("period_frames", 1200)),
            local_lut_path=str(lut_raw.get("local_lut_path", f"data/local_luts/{raw['name']}.json")),
            builtin_lut_path=(
                str(lut_raw["builtin_lut_path"]) if lut_raw.get("builtin_lut_path") else None
            ),
        ),
        solver=SolverConfig(
            fill_gap_tol=int(solver_raw.get("fill_gap_tol", 12)),
            scan_pad=int(solver_raw.get("scan_pad", 2)),
            armed_threshold_px=int(solver_raw.get("armed_threshold_px", 930)),
            fall_drop_px=int(solver_raw.get("fall_drop_px", 16)),
            near_empty_px=int(solver_raw.get("near_empty_px", 26)),
            confirm_advance=int(solver_raw.get("confirm_advance", 8)),
            max_candidates=int(solver_raw.get("max_candidates", 4)),
        ),
        capture=CaptureConfig(
            preferred_backends=tuple(cap_raw.get("preferred_backends", ["replay"])),
            target_hz=float(cap_raw.get("target_hz", 60.0)),
            window_title_patterns=tuple(cap_raw.get("window_title_patterns", ["明日方舟", "Arknights"])),
            process_names=tuple(cap_raw.get("process_names", ["Arknights.exe"])),
            crop_client_area=bool(cap_raw.get("crop_client_area", True)),
            ui_scaler=float(cap_raw.get("ui_scaler", 1.0)),
        ),
    )


def resolve_profile(name_or_path: str | Path, profiles_dir: Path | None = None) -> ProfileConfig:
    """Resolve either an explicit YAML file path or a built-in profile name like 'pc_1440p'."""
    candidate = Path(name_or_path)
    if candidate.is_file():
        return load_profile(candidate)
    base_dir = profiles_dir or DEFAULT_PROFILES_DIR
    named = base_dir / f"{name_or_path}.yaml"
    if named.is_file():
        return load_profile(named)
    raise FileNotFoundError(f"Profile not found: {name_or_path} (searched {base_dir})")


def list_profiles(profiles_dir: Path | None = None) -> list[str]:
    """List built-in profile names."""
    base_dir = profiles_dir or DEFAULT_PROFILES_DIR
    if not base_dir.is_dir():
        return []
    return sorted(p.stem for p in base_dir.glob("*.yaml"))
