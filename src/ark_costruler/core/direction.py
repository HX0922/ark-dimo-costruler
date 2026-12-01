"""Stage 3: Direction state machine (RISING -> ARMED -> FALLING -> RISING + cycle wrap)."""

from __future__ import annotations

from dataclasses import dataclass

from ark_costruler.types import Direction


@dataclass(frozen=True, slots=True)
class DirectionSnapshot:
    direction: Direction
    cycle: int
    last_fill_px: int | None


class DirectionStateMachine:
    """Resolves rising/falling ambiguity for identical pixel widths across a 1200-frame cycle.

    Transitions (Technical Report §2.3):
        RISING --(fill >= armed_threshold_px)--> ARMED
        ARMED  --(prev_fill - fill >= fall_drop_px)--> FALLING
        FALLING --(prev_fill <= near_empty_px and fill > prev_fill)--> RISING (cycle += 1)
    """

    def __init__(
        self,
        *,
        armed_threshold_px: int = 930,
        fall_drop_px: int = 16,
        near_empty_px: int = 26,
    ) -> None:
        self.armed_threshold_px = armed_threshold_px
        self.fall_drop_px = fall_drop_px
        self.near_empty_px = near_empty_px

        self.direction: Direction = Direction.RISING
        self.cycle: int = 0
        self.last_fill_px: int | None = None

    def reset(self) -> None:
        self.direction = Direction.RISING
        self.cycle = 0
        self.last_fill_px = None

    @property
    def is_rising(self) -> bool:
        return self.direction != Direction.FALLING

    def peek(self, fill_px: int) -> DirectionSnapshot:
        """Purely compute the next FSM state for ``fill_px`` without mutating internal state."""
        direction = self.direction
        cycle = self.cycle
        prev = self.last_fill_px

        if direction == Direction.RISING:
            if fill_px >= self.armed_threshold_px:
                direction = Direction.ARMED
        elif direction == Direction.ARMED:
            if prev is not None and (prev - fill_px) >= self.fall_drop_px:
                direction = Direction.FALLING
        elif direction == Direction.FALLING:
            if prev is not None and prev <= self.near_empty_px and fill_px > prev:
                direction = Direction.RISING
                cycle += 1

        return DirectionSnapshot(direction=direction, cycle=cycle, last_fill_px=fill_px)

    def apply(self, snapshot: DirectionSnapshot) -> None:
        """Commit a previously peeked transition snapshot."""
        self.direction = snapshot.direction
        self.cycle = snapshot.cycle
        self.last_fill_px = snapshot.last_fill_px

    def update(self, fill_px: int) -> DirectionSnapshot:
        """Advance state machine immediately using ``fill_px``."""
        snap = self.peek(fill_px)
        self.apply(snap)
        return snap
