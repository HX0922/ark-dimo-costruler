"""Stage 1: Multi-candidate orange seal-bar front-edge extraction."""

from __future__ import annotations

from ark_costruler.core.color import is_orange
from ark_costruler.types import OrangeRun, PixelRow

FILL_GAP_TOL = 12  # Bridge white cursor / dark seams without splitting runs
SCAN_PAD = 2       # Recover 1-2px clipped at peak edge (1109 vs 1108 boundary)
MAX_CANDIDATES = 4


def extract_runs(row: PixelRow, fill_gap_tol: int = FILL_GAP_TOL) -> list[OrangeRun]:
    """Scan a horizontal RGB pixel row and return gap-bridged orange segments sorted by length desc."""
    runs: list[OrangeRun] = []
    width = len(row)
    x = 0

    while x < width:
        if not is_orange(row[x]):
            x += 1
            continue

        start = x
        gap = 0
        while x < width and (is_orange(row[x]) or gap < fill_gap_tol):
            if is_orange(row[x]):
                gap = 0
            else:
                gap += 1
            x += 1

        right_edge = x - gap
        if right_edge > start:
            runs.append(OrangeRun(start=start, right_edge=right_edge))

    runs.sort(key=lambda r: (r.length, r.right_edge), reverse=True)
    return runs


def extract_candidates(
    row: PixelRow,
    *,
    fill_gap_tol: int = FILL_GAP_TOL,
    scan_pad: int = SCAN_PAD,
    max_candidates: int = MAX_CANDIDATES,
) -> list[int]:
    """Extract up to ``max_candidates`` right-edge pixel positions (descending by run length).

    Uses right-edge anchoring so left-edge occlusion by operator portraits does not corrupt
    the bar's front edge position, and returns multiple candidates so mid-bar cuts (e.g.
    Myrtle's skill-ready icon during 0.2x bullet time) still keep the true front edge alive
    for Stage 4's monotonic solver.
    """
    runs = extract_runs(row, fill_gap_tol=fill_gap_tol)
    return [run.right_edge + scan_pad for run in runs[:max_candidates]]
