"""Timeline file JSON & MM:SS:FF timecode compatibility with ArknightsCostBarRuler."""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable

DEFAULT_TIMELINE_FPS = 30
DEFAULT_NODE_COLORS: tuple[str, ...] = (
    "#ff6347",
    "#4682b4",
    "#32cd32",
    "#ffd700",
    "#9370db",
    "#ffa500",
)


def frames_to_timecode(frames: int | None, *, fps: int = DEFAULT_TIMELINE_FPS) -> str:
    """Format logical frames into ``MM:SS:FF`` (compatible with ArknightsCostBarRuler 30 FPS)."""
    if frames is None:
        return "--:--:--"
    sign = "-" if frames < 0 else ""
    total = abs(int(frames))
    ff = total % fps
    total_sec = total // fps
    ss = total_sec % 60
    mm = total_sec // 60
    return f"{sign}{mm:02d}:{ss:02d}:{ff:02d}"


def timecode_to_frames(text: str, *, fps: int = DEFAULT_TIMELINE_FPS) -> int:
    """Parse ``MM:SS:FF`` (or ``SS:FF``) string into logical frames."""
    raw = text.strip()
    negative = raw.startswith("-")
    if negative:
        raw = raw[1:]
    parts = [int(p) for p in raw.split(":")]
    if len(parts) == 3:
        mm, ss, ff = parts
    elif len(parts) == 2:
        mm, ss, ff = 0, parts[0], parts[1]
    else:
        raise ValueError(f"Invalid MM:SS:FF timecode: {text!r}")
    total = (mm * 60 + ss) * fps + ff
    return -total if negative else total


def frames_to_game_timecode(frames: int | None) -> str:
    """Convert absolute logic frames to Arknights in-game ``MM:SS:FF`` accounting for the 10th-second 31-frame quirk.

    Per empirical game-engine rounding (docs/domain-mechanics.md §3):
    - Seconds 0..9:  30 frames each (frames 0..299)
    - Second 10:     31 frames (frames 300..330 -> 00:10:00 .. 00:10:30)
    - Seconds 11+:   30 frames each (frame 331 -> 00:11:00, etc.)
    """
    if frames is None:
        return "--:--:--"
    sign = "-" if frames < 0 else ""
    total = abs(int(frames))
    if total < 300:
        total_sec, ff = divmod(total, 30)
    elif total <= 330:
        total_sec, ff = 10, total - 300
    else:
        shifted = total - 331
        total_sec = 11 + shifted // 30
        ff = shifted % 30
    mm, ss = divmod(total_sec, 60)
    return f"{sign}{mm:02d}:{ss:02d}:{ff:02d}"


def game_timecode_to_frames(text: str) -> int:
    """Inverse of ``frames_to_game_timecode`` (accounting for the 10th-second 31-frame rounding)."""
    raw = text.strip()
    negative = raw.startswith("-")
    if negative:
        raw = raw[1:]
    parts = [int(p) for p in raw.split(":")]
    if len(parts) == 3:
        mm, ss, ff = parts
    elif len(parts) == 2:
        mm, ss, ff = 0, parts[0], parts[1]
    else:
        raise ValueError(f"Invalid MM:SS:FF timecode: {text!r}")
    total_sec = mm * 60 + ss
    if total_sec < 10:
        total = total_sec * 30 + ff
    elif total_sec == 10:
        total = 300 + ff
    else:
        total = 331 + (total_sec - 11) * 30 + ff
    return -total if negative else total


@dataclass(frozen=True, slots=True)
class TimelineNode:
    """Compatible with ArknightsCostBarRuler timeline_tool JSON node schema."""

    frame: int
    name: str
    color: str = DEFAULT_NODE_COLORS[0]

    def to_dict(self) -> dict[str, object]:
        return {
            "frame": int(self.frame),
            "name": self.name,
            "color": self.color,
        }

    @classmethod
    def from_dict(cls, data: dict[str, object]) -> TimelineNode:
        frame = int(data["frame"])  # type: ignore[arg-type]
        name = str(data.get("name", f"Node@{frames_to_timecode(frame)}"))
        color = str(data.get("color", DEFAULT_NODE_COLORS[0]))
        return cls(frame=frame, name=name, color=color)


def load_timeline(path: str | Path) -> list[TimelineNode]:
    """Load a UTF-8 JSON array of timeline nodes saved by ArknightsCostBarRuler."""
    raw = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(raw, list):
        raise ValueError(f"Expected JSON array in timeline file: {path}")
    return [TimelineNode.from_dict(item) for item in raw]


def save_timeline(path: str | Path, nodes: Iterable[TimelineNode]) -> Path:
    """Save timeline nodes in ArknightsCostBarRuler-compatible JSON array format."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    payload = [node.to_dict() for node in sorted(nodes, key=lambda n: n.frame)]
    target.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return target
