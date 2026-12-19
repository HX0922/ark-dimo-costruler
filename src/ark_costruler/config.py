"""Configuration models and YAML profile loader."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
import sys
from typing import Any

try:
    import yaml as _yaml
except ImportError:  # pragma: no cover - optional dependency fallback
    _yaml = None

from ark_costruler.types import ARKNIGHTS_WINDOW_TITLES, PlatformKind, Rect, Resolution


def _resolve_default_profiles_dir() -> Path:
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        bundled = Path(meipass) / "configs" / "profiles"
        if bundled.is_dir():
            return bundled
    if getattr(sys, "frozen", False):
        sibling = Path(sys.executable).resolve().parent / "configs" / "profiles"
        if sibling.is_dir():
            return sibling
    return Path(__file__).resolve().parents[2] / "configs" / "profiles"


DEFAULT_PROFILES_DIR = _resolve_default_profiles_dir()


@dataclass(frozen=True, slots=True)
class LutConfig:
    native_full_px: int = 1108
    entry_offset: int = 541
    period_frames: int = 1200
    rise_frames: int = 1139
    peak_frames: int = 1
    nominal_bar_width: float | None = None
    nominal_bar_offset: float = 0.0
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
    window_title_patterns: tuple[str, ...] = ARKNIGHTS_WINDOW_TITLES
    process_names: tuple[str, ...] = ("Arknights.exe",)
    crop_client_area: bool = True
    ui_scaler: float = 1.0


@dataclass(frozen=True, slots=True)
class DirectionCueConfig:
    """Where the seal bar's rising/falling look is sampled, relative to ``seal_bar_roi``.

    ``glow_rows``: y offsets from ``seal_bar_roi.y`` of the frame-glow rows just above and below
    the bar (gold while rising late, red while falling, none early in rising).
    ``marker_left`` / ``marker_right``: x spans of the end markers on the bar's centre row, the left
    one from ``seal_bar_roi.x`` and the right one from the ROI's right edge.
    """

    glow_rows: tuple[int, ...]
    marker_left: tuple[int, int]
    marker_right: tuple[int, int]


def _parse_direction_cue(data: Any) -> DirectionCueConfig | None:
    if not isinstance(data, dict):
        return None
    left = [int(v) for v in data["marker_left"]]
    right = [int(v) for v in data["marker_right"]]
    return DirectionCueConfig(
        glow_rows=tuple(int(v) for v in data["glow_rows"]),
        marker_left=(left[0], left[1]),
        marker_right=(right[0], right[1]),
    )


@dataclass(frozen=True, slots=True)
class AltUiScaleConfig:
    """Optional alternate in-game UI scale layout (e.g. PC 100% vs default 90%)."""

    ui_scaler: float
    seal_bar_roi: Rect
    cost_bar_roi: Rect
    native_full_px: int
    nominal_bar_width: float | None = None
    nominal_bar_offset: float = 0.0
    builtin_lut_path: str | None = None
    local_lut_path: str | None = None
    armed_threshold_px: int = 700
    fall_drop_px: int = 12
    near_empty_px: int = 20
    cost_bar_lead_px: float = 0.0
    direction_cue: DirectionCueConfig | None = None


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
    alt_ui_scale: AltUiScaleConfig | None = None
    # DP fill that lies left of cost_bar_roi and never reads as bright white (faint gradient):
    # the fill spans cost_bar_roi.width + cost_bar_lead_px per DP.
    cost_bar_lead_px: float = 0.0
    # Rising/falling look of the seal bar (frame glow, end markers); None = not measured yet.
    direction_cue: DirectionCueConfig | None = None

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


def _strip_yaml_comment(line: str) -> str:
    """Strip inline ``#`` comments outside single/double-quoted strings."""
    in_quote: str | None = None
    for idx, ch in enumerate(line):
        if ch in ("'", '"') and (idx == 0 or line[idx - 1] != "\\"):
            if in_quote is None:
                in_quote = ch
            elif in_quote == ch:
                in_quote = None
        elif ch == "#" and in_quote is None:
            return line[:idx]
    return line


def _parse_yaml_scalar(raw: str) -> Any:
    text = raw.strip()
    if not text:
        return ""
    if (text.startswith('"') and text.endswith('"')) or (text.startswith("'") and text.endswith("'")):
        return text[1:-1]
    if text.startswith("[") and text.endswith("]"):
        inner = text[1:-1].strip()
        if not inner:
            return []
        return [_parse_yaml_scalar(part) for part in inner.split(",")]
    lower = text.lower()
    if lower == "true":
        return True
    if lower == "false":
        return False
    if lower in ("null", "~"):
        return None
    try:
        return int(text)
    except ValueError:
        pass
    try:
        return float(text)
    except ValueError:
        return text


def _load_simple_yaml(text: str) -> dict[str, Any]:
    """Minimal stdlib YAML parser for flat/nested profile configs when PyYAML is absent."""
    cleaned: list[tuple[int, str]] = []
    for raw_line in text.splitlines():
        body = _strip_yaml_comment(raw_line).rstrip()
        if not body.strip():
            continue
        indent = len(body) - len(body.lstrip(" "))
        cleaned.append((indent, body.lstrip(" ")))

    root: dict[str, Any] = {}
    stack: list[tuple[int, Any]] = [(-1, root)]

    for idx, (indent, content) in enumerate(cleaned):
        while len(stack) > 1 and indent <= stack[-1][0]:
            stack.pop()
        container = stack[-1][1]

        if content.startswith("- "):
            if not isinstance(container, list):
                raise ValueError(f"Unexpected YAML list item: {content}")
            container.append(_parse_yaml_scalar(content[2:]))
            continue

        if ":" not in content:
            raise ValueError(f"Invalid YAML line: {content}")
        key, rest = content.split(":", 1)
        key = key.strip()
        val_str = rest.strip()
        if val_str:
            container[key] = _parse_yaml_scalar(val_str)
        else:
            next_is_list = idx + 1 < len(cleaned) and cleaned[idx + 1][0] > indent and cleaned[idx + 1][1].startswith("- ")
            child: Any = [] if next_is_list else {}
            container[key] = child
            stack.append((indent, child))

    return root


def load_profile(path: str | Path) -> ProfileConfig:
    """Load a platform profile from a YAML file."""
    file_path = Path(path)
    text = file_path.read_text(encoding="utf-8")
    raw = _yaml.safe_load(text) if _yaml is not None else _load_simple_yaml(text)
    if not isinstance(raw, dict):
        raise ValueError(f"Invalid profile YAML: {file_path}")

    res_raw = raw["native_resolution"]
    lut_raw = raw.get("lut", {})
    solver_raw = raw.get("solver", {})
    cap_raw = raw.get("capture", {})
    alt_raw = raw.get("alt_ui_scale")

    alt_cfg: AltUiScaleConfig | None = None
    if isinstance(alt_raw, dict):
        alt_cfg = AltUiScaleConfig(
            ui_scaler=float(alt_raw.get("ui_scaler", 1.0)),
            seal_bar_roi=_parse_rect(alt_raw["seal_bar_roi"]),
            cost_bar_roi=_parse_rect(alt_raw["cost_bar_roi"]),
            native_full_px=int(alt_raw["native_full_px"]),
            nominal_bar_width=(
                float(alt_raw["nominal_bar_width"])
                if alt_raw.get("nominal_bar_width") is not None
                else None
            ),
            nominal_bar_offset=float(alt_raw.get("nominal_bar_offset", 0.0)),
            builtin_lut_path=(
                str(alt_raw["builtin_lut_path"]) if alt_raw.get("builtin_lut_path") else None
            ),
            local_lut_path=(
                str(alt_raw["local_lut_path"]) if alt_raw.get("local_lut_path") else None
            ),
            armed_threshold_px=int(alt_raw.get("armed_threshold_px", 700)),
            fall_drop_px=int(alt_raw.get("fall_drop_px", 12)),
            near_empty_px=int(alt_raw.get("near_empty_px", 20)),
            cost_bar_lead_px=float(alt_raw.get("cost_bar_lead_px", 0.0)),
            direction_cue=_parse_direction_cue(alt_raw.get("direction_cue")),
        )

    return ProfileConfig(
        name=str(raw["name"]),
        platform=PlatformKind(str(raw["platform"])),
        description=str(raw.get("description", "")),
        native_resolution=Resolution(width=int(res_raw["width"]), height=int(res_raw["height"])),
        seal_bar_roi=_parse_rect(raw["seal_bar_roi"]),
        cost_bar_roi=_parse_rect(raw["cost_bar_roi"]),
        cost_bar_lead_px=float(raw.get("cost_bar_lead_px", 0.0)),
        direction_cue=_parse_direction_cue(raw.get("direction_cue")),
        pause_indicator_roi=_parse_rect(raw["pause_indicator_roi"]),
        battle_indicator_roi=_parse_rect(raw["battle_indicator_roi"]),
        lut=LutConfig(
            native_full_px=int(lut_raw.get("native_full_px", 1108)),
            entry_offset=int(lut_raw.get("entry_offset", 541)),
            period_frames=int(lut_raw.get("period_frames", 1200)),
            rise_frames=int(lut_raw.get("rise_frames", 1139)),
            peak_frames=int(lut_raw.get("peak_frames", 1)),
            nominal_bar_width=(
                float(lut_raw["nominal_bar_width"])
                if lut_raw.get("nominal_bar_width") is not None
                else None
            ),
            nominal_bar_offset=float(lut_raw.get("nominal_bar_offset", 0.0)),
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
            window_title_patterns=tuple(cap_raw.get("window_title_patterns", list(ARKNIGHTS_WINDOW_TITLES))),
            process_names=tuple(cap_raw.get("process_names", ["Arknights.exe"])),
            crop_client_area=bool(cap_raw.get("crop_client_area", True)),
            ui_scaler=float(cap_raw.get("ui_scaler", 1.0)),
        ),
        alt_ui_scale=alt_cfg,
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
