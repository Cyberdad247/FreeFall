"""Frame privacy guard for tests and benchmarks against one target app.

With `--target-app`, the client must send only that app's windows at their
screen positions, everything else black. `lit_outside` measures how much of a
frame is lit outside a box around the app, so a run can refuse to continue
when capture is not limited to the target. This is a heuristic check on one
observed frame (a padded box, 2% tolerance), not proof that every frame is
isolated; the enforcement is the client's per-frame window mask.
"""
from __future__ import annotations

from io import BytesIO

from PIL import Image, ImageChops, ImageDraw

LIT = 24  # gray level above which a pixel counts as content
MAX_LIT_OUTSIDE = 0.02


def lit_outside(jpeg: bytes, box: tuple[int, int, int, int]) -> float:
    """Share of lit pixels outside `box` (x0, y0, x1, y1) in frame pixels."""
    with Image.open(BytesIO(jpeg)) as im:
        g = im.convert("L")
    x0, y0, x1, y1 = box
    mask = Image.new("L", g.size, 255)
    ImageDraw.Draw(mask).rectangle((x0, y0, x1, y1), fill=0)
    lit = g.point(lambda v: 255 if v > LIT else 0)
    hist = ImageChops.multiply(lit, mask).histogram()
    inside = max(0, min(x1, g.width) - max(x0, 0)) * max(0, min(y1, g.height) - max(y0, 0))
    return hist[255] / max(1, g.width * g.height - inside)


def box_around(points: list[tuple[int, int, int, int]], margin_x: int = 60, margin_y: int = 80) -> tuple[int, int, int, int]:
    """Box around element rects (x, y, w, h) plus margins for window chrome."""
    return (
        min(p[0] for p in points) - margin_x,
        min(p[1] for p in points) - margin_y,
        max(p[0] + p[2] for p in points) + margin_x,
        max(p[1] + p[3] for p in points) + margin_y,
    )


def check(jpeg: bytes, box: tuple[int, int, int, int], limit: float = MAX_LIT_OUTSIDE) -> None:
    frac = lit_outside(jpeg, box)
    if frac > limit:
        raise RuntimeError(f"frame shows content outside the target app ({frac:.1%} lit); refusing to continue")
