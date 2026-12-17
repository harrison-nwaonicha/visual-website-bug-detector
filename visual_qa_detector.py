"""
Visual Website Bug Detector
---------------------------
Compare two screenshots, find what changed, and draw boxes around it.

Honest note: this is NOT AI and NOT machine learning, and it does no OCR
(it never reads the words in a picture).
It is pixel comparison. A pixel is one tiny dot of colour in a picture.
The program checks the dots, finds dots that changed a lot, groups nearby
changed dots together, and draws a red box around each group.

Version 3 adds real, plain-maths evidence around that same pixel check:
optional whole-page shift alignment, windowed SSIM similarity, a DCT
perceptual hash (pHash), per-area density and colour-change numbers,
a JUnit XML file for test runners, and JSON/TOML config files.
None of that proves a bug. A person still decides what a change means.

Only one extra library is needed: Pillow (for opening pictures).
Everything else is the Python standard library, so it runs on an old laptop.
"""

from __future__ import annotations

import argparse
import base64
import html
import io
import json
import math
import sys
import xml.etree.ElementTree as ET
from collections import deque
from dataclasses import asdict, dataclass
from pathlib import Path

from PIL import Image, ImageChops, ImageDraw, ImageFilter, ImageOps

# A pixel counts as "changed" if any colour channel moves by more than this.
# 30 ignores tiny changes, like a screenshot being saved again.
PIXEL_THRESHOLD = 30

# We group the picture into small squares. This makes the program fast,
# even on an old laptop.
CELL_SIZE = 12

# A square must have at least this many changed pixels to count.
MIN_CHANGED_IN_CELL = 6

# Safety cap for an old laptop: 30 megapixels is already far bigger than any
# normal screenshot (a 1920 x 1080 screen is about 2 megapixels). Bigger
# pictures, or a before/after pair whose shared canvas is bigger, are
# refused with a clear message instead of freezing the machine.
MAX_IMAGE_PIXELS = 30_000_000

# Alignment only looks for a small whole-page shift, up to this many pixels
# each way. It is for "the page scrolled a few pixels", not for finding a
# moved button, and a small limit keeps the search fast and predictable.
MAX_ALIGN_SHIFT = 16

# Anti-alias cleanup only ever touches a moderate colour change: no more
# than this far above the threshold, and never a strong change at all.
ANTI_ALIAS_MAX_EXTRA = 90
ANTI_ALIAS_MAX_DELTA = 140


@dataclass
class ChangeBox:
    """One red box around a changed area."""

    left: int
    top: int
    right: int
    bottom: int
    changed_pixels: int
    page_percent: float = 0.0
    severity: str = "Low"
    # Version 3 evidence. density is a fraction from 0 to 1: changed
    # pixels divided by every pixel inside the box. colour_delta is the
    # average largest red/green/blue change, 0-255, over the changed
    # pixels in this area. likely_type is a careful guess from shape and
    # density only -- never proof of what the area is, and never a bug.
    density: float = 0.0
    colour_delta: float = 0.0
    likely_type: str = "mixed visual change"
    evidence: str = ""

    @property
    def width(self) -> int:
        return self.right - self.left

    @property
    def height(self) -> int:
        return self.bottom - self.top


@dataclass
class IgnoreArea:
    """A place to skip, like a date, advert or moving banner.

    Coordinates are pixels: left/top is where it starts, right/bottom where
    it ends. The app lets Harry type x, y, width and height instead.
    """

    left: int
    top: int
    right: int
    bottom: int
    label: str = "Ignored area"

    @classmethod
    def from_xywh(cls, x, y, width, height, label="Ignored area"):
        x, y, width, height = int(x), int(y), int(width), int(height)
        if width <= 0 or height <= 0:
            raise ValueError("An ignore area needs a width and height above 0.")
        return cls(x, y, x + width, y + height, str(label or "Ignored area")[:80])


def parse_ignore_area(text: str) -> IgnoreArea:
    """Read 'x,y,width,height' or 'x,y,width,height:Date' from the command line."""
    numbers, _, label = str(text).partition(":")
    parts = [part.strip() for part in numbers.split(",")]
    if len(parts) != 4:
        raise ValueError("Ignore area must be x,y,width,height, for example 0,0,300,80:Banner")
    return IgnoreArea.from_xywh(*parts, label=label.strip() or "Ignored area")


@dataclass
class ComparisonResult:
    before_size: tuple[int, int]
    after_size: tuple[int, int]
    canvas_size: tuple[int, int]
    size_changed: bool
    changed_pixels: int
    total_pixels: int
    change_percent: float
    boxes: list[ChangeBox]
    ignore_noise_threshold: int = PIXEL_THRESHOLD
    ignore_areas: list[IgnoreArea] = None
    ignored_pixels: int = 0
    checked_pixels: int = 0
    max_change_percent: float | None = None
    passed: bool | None = None
    # Version 3 evidence, all with defaults so old code that builds a
    # ComparisonResult by hand still works. ssim is windowed structural
    # similarity (-1 to 1; 1 means the downscaled grey pictures match).
    # The pHashes are 64-bit DCT perceptual hashes as 16 hex characters,
    # and phash_distance is how many of those 64 bits differ.
    # shift_x/shift_y say how far the after picture's content had moved
    # right/down compared with before, when alignment was asked for.
    ssim: float | None = None
    phash_before: str = ""
    phash_after: str = ""
    phash_distance: int | None = None
    shift_x: int = 0
    shift_y: int = 0
    alignment_used: bool = False
    anti_alias_pixels: int = 0
    # Edge strip with no after-picture data after shifting back. It is
    # skipped, not counted as changed, and kept apart from ignore areas.
    alignment_border_pixels: int = 0

    def __post_init__(self):
        if self.ignore_areas is None:
            self.ignore_areas = []
        if not self.checked_pixels:
            self.checked_pixels = max(
                0, self.total_pixels - self.ignored_pixels - self.alignment_border_pixels
            )


def _put_on_canvas(image: Image.Image, size: tuple[int, int]) -> Image.Image:
    """Put a picture at the top-left of a white canvas."""
    canvas = Image.new("RGB", size, "white")
    canvas.paste(image.convert("RGB"), (0, 0))
    return canvas


def _difference_magnitude(before: Image.Image, after: Image.Image) -> Image.Image:
    """One grey picture: the biggest red/green/blue change, 0-255, per pixel."""
    red, green, blue = ImageChops.difference(before, after).split()
    return ImageChops.lighter(ImageChops.lighter(red, green), blue)


def _changed_pixel_mask(
    before: Image.Image, after: Image.Image, threshold: int = PIXEL_THRESHOLD
) -> Image.Image:
    """
    Make a black-and-white picture.
    White = this pixel changed. Black = this pixel stayed nearly the same.
    """
    biggest = _difference_magnitude(before, after)
    return biggest.point(lambda value: 255 if value > threshold else 0)


def _white_pixels(mask: Image.Image) -> int:
    """Count 255 pixels with Pillow's C histogram, not a slow Python loop."""
    return mask.histogram()[255]


def _changed_positions(mask_bytes: bytes):
    """Yield the index of every white mask pixel.

    bytes.find runs in C, so Python only does work for pixels that really
    changed. On a mostly unchanged screenshot that is far faster than
    walking every pixel on an old laptop.
    """
    position = mask_bytes.find(255)
    while position != -1:
        yield position
        position = mask_bytes.find(255, position + 1)


def _suppress_anti_alias(mask: Image.Image, magnitude: Image.Image, threshold: int) -> int:
    """Remove isolated, moderate edge pixels from the mask. Returns how many.

    Anti-aliasing is the soft fringe a screen draws around letters and
    curves, and a screenshot saved again can move those fringe pixels a
    little. This cleanup is deliberately narrow, so it cannot hide a real
    area: a pixel is only removed when ALL of these are true --

    * its colour change is moderate: above the threshold, but no more
      than ANTI_ALIAS_MAX_EXTRA above it and never above
      ANTI_ALIAS_MAX_DELTA of 255 (a strong change always stays);
    * it is isolated or on a hair-thin line: at most 2 of its 8
      neighbours changed. The inside of a shape has 8, a straight edge
      has 5 and even a corner has 3, so solid areas and their edges stay.

    Neighbours are read from the mask as it was before cleanup, so the
    result does not depend on the order pixels are visited.
    """
    ceiling = min(ANTI_ALIAS_MAX_DELTA, threshold + ANTI_ALIAS_MAX_EXTRA)
    if ceiling <= threshold:
        return 0
    width, height = mask.size
    original = mask.tobytes()
    deltas = magnitude.tobytes()
    remove = []
    for position in _changed_positions(original):
        if deltas[position] > ceiling:
            continue
        x, y = position % width, position // width
        neighbours = 0
        for dy in (-1, 0, 1):
            row = y + dy
            if not 0 <= row < height:
                continue
            for dx in (-1, 0, 1):
                column = x + dx
                if (dx or dy) and 0 <= column < width and original[row * width + column]:
                    neighbours += 1
        if neighbours <= 2:
            remove.append(position)
    if remove:
        cleaned = bytearray(original)
        for position in remove:
            cleaned[position] = 0
        mask.frombytes(bytes(cleaned))
    return len(remove)


# ----------------------------------------------------------------- alignment
def _shift_score(before_interior: Image.Image, after: Image.Image,
                 margin: int, shift_x: int, shift_y: int) -> float:
    """Mean grey difference for one guess. Lower is a better fit.

    The same fixed inside part of the before picture is used for every
    guess, so a big shift can never "win" just by cropping a changed
    border out of the comparison.
    """
    width, height = before_interior.size
    left, top = margin + shift_x, margin + shift_y
    difference = ImageChops.difference(
        before_interior, after.crop((left, top, left + width, top + height)))
    histogram = difference.histogram()
    return sum(value * count for value, count in enumerate(histogram)) / (width * height)


def find_shift(before: Image.Image, after: Image.Image,
               max_shift: int = MAX_ALIGN_SHIFT) -> tuple[int, int]:
    """Find a small whole-page shift of the after picture, in pixels.

    Returns (shift_x, shift_y): how far the after content moved right and
    down compared with before. The search is real but cheap: it starts on
    a grey copy no wider than about 512 pixels, tries every shift up to
    +/-max_shift there, then zooms back in stages, re-checking a small
    window around the best guess each time and finishing at full size, so
    the answer is an exact pixel shift. Ties prefer the smaller shift, so
    a flat or unchanged page reports (0, 0).

    Limit: one global shift only. If different parts of the page moved
    different ways, no single shift is right and the boxes will say so.
    """
    width, height = before.size
    # Keep a real interior to score: never shift by more than a quarter
    # of the smaller side.
    max_shift = min(max_shift, width // 4, height // 4)
    if max_shift <= 0:
        return 0, 0
    before_grey, after_grey = before.convert("L"), after.convert("L")

    factor = max(1, math.ceil(max(width, height) / 512))
    factors = []
    while factor > 1:
        factors.append(factor)
        factor = max(1, factor // 2)
    factors.append(1)

    estimate_x = estimate_y = 0
    previous = None
    for factor in factors:
        if factor == 1:
            small_before, small_after = before_grey, after_grey
        else:
            size = (max(1, round(width / factor)), max(1, round(height / factor)))
            small_before = before_grey.resize(size, Image.Resampling.BOX)
            small_after = after_grey.resize(size, Image.Resampling.BOX)
        margin = math.ceil(max_shift / factor)
        margin = min(margin, (small_before.width - 1) // 2, (small_before.height - 1) // 2)
        if margin <= 0:
            continue
        interior = small_before.crop(
            (margin, margin, small_before.width - margin, small_before.height - margin))
        if previous is None:
            centres = (0, 0)
            radius = margin
        else:
            centres = (round(estimate_x / factor), round(estimate_y / factor))
            radius = math.ceil(previous / factor) + 1
        best = None
        for shift_y in range(max(-margin, centres[1] - radius),
                             min(margin, centres[1] + radius) + 1):
            for shift_x in range(max(-margin, centres[0] - radius),
                                 min(margin, centres[0] + radius) + 1):
                score = _shift_score(interior, small_after, margin, shift_x, shift_y)
                key = (score, abs(shift_x) + abs(shift_y), abs(shift_x), abs(shift_y))
                if best is None or key < best[0]:
                    best = (key, shift_x, shift_y)
        estimate_x = max(-max_shift, min(max_shift, best[1] * factor))
        estimate_y = max(-max_shift, min(max_shift, best[2] * factor))
        previous = factor
    return estimate_x, estimate_y


def _shift_back(image: Image.Image, shift_x: int, shift_y: int) -> Image.Image:
    """Move the after picture back by the found shift, on a white canvas."""
    canvas = Image.new("RGB", image.size, "white")
    canvas.paste(image, (-shift_x, -shift_y))
    return canvas


# ------------------------------------------------------- similarity evidence
def _downscale_grey(image: Image.Image, longest: int = 320) -> Image.Image:
    grey = image.convert("L")
    if max(grey.size) <= longest:
        return grey
    scale = longest / max(grey.size)
    size = (max(1, round(grey.width * scale)), max(1, round(grey.height * scale)))
    return grey.resize(size, Image.Resampling.BOX)


def compute_ssim(before: Image.Image, after: Image.Image,
                 window: int = 8, step: int = 4) -> float:
    """Real windowed SSIM (structural similarity) on downscaled grey copies.

    Both pictures are made grey and shrunk to at most 320 pixels on the
    longest side (that is what makes this fast enough for an old laptop,
    and it also means a one-pixel change may barely move the score).
    SSIM is then worked out in 8 x 8 windows every 4 pixels -- brightness,
    contrast and structure, with the standard C1/C2 constants for 0-255
    pixels -- and averaged. 1.0 means the grey copies match; lower means
    more structural difference. It is evidence, not a pass mark, and it
    cannot see colour-only changes that keep the same brightness.
    """
    first, second = _downscale_grey(before), _downscale_grey(after)
    if first.size != second.size:  # same canvas normally; stay safe anyway
        second = second.resize(first.size, Image.Resampling.BOX)
    width, height = first.size
    a, b = first.tobytes(), second.tobytes()
    c1, c2 = (0.01 * 255) ** 2, (0.03 * 255) ** 2

    def starts(length: int) -> list[int]:
        if length <= window:
            return [0]
        places = list(range(0, length - window + 1, step))
        if places[-1] != length - window:
            places.append(length - window)
        return places

    total, windows = 0.0, 0
    for top in starts(height):
        box_height = min(window, height - top)
        for left in starts(width):
            box_width = min(window, width - left)
            count = box_width * box_height
            sum_a = sum_b = sum_aa = sum_bb = sum_ab = 0
            for y in range(top, top + box_height):
                start = y * width + left
                row_a = a[start:start + box_width]
                row_b = b[start:start + box_width]
                sum_a += sum(row_a)
                sum_b += sum(row_b)
                sum_aa += sum(value * value for value in row_a)
                sum_bb += sum(value * value for value in row_b)
                sum_ab += sum(x * y_ for x, y_ in zip(row_a, row_b))
            mean_a, mean_b = sum_a / count, sum_b / count
            var_a = max(0.0, sum_aa / count - mean_a ** 2)
            var_b = max(0.0, sum_bb / count - mean_b ** 2)
            covariance = sum_ab / count - mean_a * mean_b
            total += ((2 * mean_a * mean_b + c1) * (2 * covariance + c2)
                      / ((mean_a ** 2 + mean_b ** 2 + c1) * (var_a + var_b + c2)))
            windows += 1
    return max(-1.0, min(1.0, total / windows)) if windows else 1.0


# Cosine table for a 32-point DCT-II, built once. Only the 8 lowest
# frequencies are ever needed, so only those 8 rows are kept.
_DCT_COSINES = [[math.cos((2 * n + 1) * k * math.pi / 64) for n in range(32)]
                for k in range(8)]


def perceptual_hash(image: Image.Image) -> str:
    """64-bit DCT perceptual hash (pHash) as 16 hex characters.

    Grey, shrunk to 32 x 32, a real two-dimensional DCT-II, keep the 8 x 8
    lowest frequencies (the broad shapes, not the fine detail), then one
    bit per coefficient: 1 when it is above the median of the 63
    non-average coefficients. Similar-looking pages get similar hashes.

    Honest limits: it sees broad grey structure only. A flat colour change,
    a small button or one wrong price can leave the hash almost or exactly
    the same, so it never replaces the pixel check.
    """
    small = image.convert("L").resize((32, 32), Image.Resampling.LANCZOS)
    pixels = small.tobytes()
    # DCT along each row first (8 low frequencies), then down each column.
    rows = [[sum(pixels[y * 32 + n] * _DCT_COSINES[k][n] for n in range(32))
             for k in range(8)] for y in range(32)]
    coefficients = []
    for k_y in range(8):
        for k_x in range(8):
            value = sum(rows[n][k_x] * _DCT_COSINES[k_y][n] for n in range(32))
            coefficients.append(round(value, 6))  # drop floating-point dust
    ordered = sorted(coefficients[1:])
    median = ordered[len(ordered) // 2]
    bits = 0
    for value in coefficients:
        bits = (bits << 1) | (1 if value > median else 0)
    return f"{bits:016x}"


def phash_distance(first: str, second: str) -> int:
    """Hamming distance: how many of the 64 pHash bits differ."""
    return bin(int(first, 16) ^ int(second, 16)).count("1")


def _likely_type(width: int, height: int, density: float,
                 page_width: int, page_height: int) -> str:
    """A careful shape-and-density guess. Wording stays honest on purpose."""
    if ((width >= 0.5 * page_width and height <= max(80, 0.15 * page_height)
            and width >= 4 * height)
            or (height >= 0.5 * page_height and width <= max(80, 0.15 * page_width)
                and height >= 4 * width)):
        return "likely bar/banner area"
    if density >= 0.75:
        return "likely solid area/colour change"
    if density <= 0.35:
        return "likely text/fine detail"
    return "mixed visual change"


def severity_for(page_percent: float) -> str:
    """
    Size only, not importance.
    A tiny wrong price can matter more than a huge new banner.
    """
    if page_percent >= 1.0:
        return "High"
    if page_percent >= 0.05:
        return "Medium"
    return "Low"


def make_heatmap(after: Image.Image, mask: Image.Image) -> Image.Image:
    """Show changed places glowing yellow and red on a dark page."""
    dark = Image.blend(after, Image.new("RGB", after.size, "#05070d"), 0.78)
    glow = mask.filter(ImageFilter.GaussianBlur(radius=9))
    colours = ImageOps.colorize(glow, black="#000000", mid="#dc2626", white="#fde047")
    # The blurred mask is also the transparency: no change, no glow.
    return Image.composite(colours, dark, glow)


def _find_boxes(mask: Image.Image, magnitude: Image.Image | None = None) -> list[ChangeBox]:
    """Group changed pixels into connected areas, with exact evidence.

    How it really works, so nobody has to guess: the picture is split into
    CELL_SIZE squares and a square counts when at least MIN_CHANGED_IN_CELL
    of its pixels changed. Squares that touch each other, corners included
    (8-connectivity), form one connected area. Cell connectivity is what
    keeps this fast on an old laptop and what stops one word becoming
    twenty boxes, one per letter.

    Everything reported about an area is then exact, not cell-sized: the
    box is tightened to the actual changed pixels in its squares,
    changed_pixels is their exact count, density is that count over the
    tight box, and colour_delta is their average largest channel change.
    Changed pixels in squares below MIN_CHANGED_IN_CELL are still in the
    overall changed-pixel total, they just do not get a box of their own.
    """
    width, height = mask.size
    deltas = magnitude.tobytes() if magnitude is not None else None

    # One pass over the changed pixels only:
    # cell -> [count, left, top, right, bottom, colour-change total]
    cells: dict[tuple[int, int], list[int]] = {}
    for position in _changed_positions(mask.tobytes()):
        x, y = position % width, position // width
        cell = cells.get((x // CELL_SIZE, y // CELL_SIZE))
        delta = deltas[position] if deltas is not None else 0
        if cell is None:
            cells[(x // CELL_SIZE, y // CELL_SIZE)] = [1, x, y, x + 1, y + 1, delta]
        else:
            cell[0] += 1
            cell[1] = min(cell[1], x)
            cell[2] = min(cell[2], y)
            cell[3] = max(cell[3], x + 1)
            cell[4] = max(cell[4], y + 1)
            cell[5] += delta
    changed_cells = {key: cell for key, cell in cells.items()
                     if cell[0] >= MIN_CHANGED_IN_CELL}

    boxes: list[ChangeBox] = []
    seen: set[tuple[int, int]] = set()
    for start in changed_cells:
        if start in seen:
            continue
        queue = deque([start])
        seen.add(start)
        group = []
        while queue:
            cell = queue.popleft()
            group.append(changed_cells[cell])
            x, y = cell
            for dx in (-1, 0, 1):
                for dy in (-1, 0, 1):
                    neighbour = (x + dx, y + dy)
                    if neighbour in changed_cells and neighbour not in seen:
                        seen.add(neighbour)
                        queue.append(neighbour)

        left = min(cell[1] for cell in group)
        top = min(cell[2] for cell in group)
        right = max(cell[3] for cell in group)
        bottom = max(cell[4] for cell in group)
        count = sum(cell[0] for cell in group)
        box_width, box_height = right - left, bottom - top
        density = count / (box_width * box_height) if box_width and box_height else 0.0
        colour_delta = sum(cell[5] for cell in group) / count if count else 0.0
        likely = _likely_type(box_width, box_height, density, width, height)
        boxes.append(ChangeBox(
            left=left, top=top, right=right, bottom=bottom,
            changed_pixels=count,
            density=density,
            colour_delta=colour_delta,
            likely_type=likely,
            evidence=(f"{density:.0%} of the {box_width} x {box_height}px box changed; "
                      f"average colour change {colour_delta:.0f}/255; "
                      f"{count:,} changed pixels"),
        ))

    # Read boxes from top to bottom, then left to right.
    return sorted(boxes, key=lambda box: (box.top, box.left))

def _open_picture(path: str | Path, label: str) -> Image.Image:
    """Open one screenshot, refusing anything too big for an old laptop.

    The size is read from the file header before the pixels are decoded,
    so a huge picture is refused cheaply instead of freezing the machine.
    """
    with Image.open(path) as image:
        if image.width * image.height > MAX_IMAGE_PIXELS:
            raise ValueError(
                f"The {label} picture is {image.width} x {image.height} "
                f"({image.width * image.height / 1_000_000:.1f} megapixels). "
                f"The limit is {MAX_IMAGE_PIXELS / 1_000_000:g} megapixels, so an old "
                "laptop stays usable. Take a normal-size screenshot and try again.")
        return image.convert("RGB")


def compare_images(
    before_path: str | Path,
    after_path: str | Path,
    threshold: int = PIXEL_THRESHOLD,
    ignore_areas: list[IgnoreArea] | None = None,
    max_change_percent: float | None = None,
    *,
    align: bool = False,
    anti_alias: bool = True,
):
    """
    Compare two screenshots.

    threshold is the ignore-noise level, from 0 to 254.
    Higher means ignore more small colour changes.

    align=True first looks for one small whole-page shift (up to
    MAX_ALIGN_SHIFT pixels each way), moves the after picture back by it,
    and skips the edge strip that then has no after data. Use it when the
    page may have scrolled a few pixels. The shift found is reported, and
    the pictures returned are the aligned ones, so the boxes line up with
    what you see. It is off by default: without it, nothing is moved.

    anti_alias=True (the default) removes only isolated, moderate edge
    pixels -- see _suppress_anti_alias for the exact, narrow rule -- and
    reports how many in anti_alias_pixels. Strong or grouped changes are
    never removed. Pass anti_alias=False for the raw pixel count.

    SSIM and the pHashes are worked out on the same pair that was compared
    (the aligned after picture when alignment was used).

    Returns:
        result, before picture, after picture, marked picture, heatmap
    """
    if not 0 <= threshold <= 254:
        raise ValueError("Ignore-noise threshold must be from 0 to 254")
    if max_change_percent is not None:
        max_change_percent = float(max_change_percent)
        if not 0 <= max_change_percent <= 100:
            raise ValueError("Pass/fail limit must be from 0 to 100 percent.")
    before_original = _open_picture(before_path, "before")
    after_original = _open_picture(after_path, "after")

    canvas_size = (
        max(before_original.width, after_original.width),
        max(before_original.height, after_original.height),
    )
    if canvas_size[0] * canvas_size[1] > MAX_IMAGE_PIXELS:
        raise ValueError(
            f"Together these screenshots need a {canvas_size[0]} x {canvas_size[1]} "
            f"canvas, over the {MAX_IMAGE_PIXELS / 1_000_000:g} megapixel limit for an "
            "old laptop. Use two normal-size screenshots of the same size.")
    before = _put_on_canvas(before_original, canvas_size)
    after = _put_on_canvas(after_original, canvas_size)

    shift_x = shift_y = 0
    if align:
        shift_x, shift_y = find_shift(before, after)
        if shift_x or shift_y:
            after = _shift_back(after, shift_x, shift_y)

    magnitude = _difference_magnitude(before, after)
    mask = magnitude.point(lambda value: 255 if value > threshold else 0)
    # Clamp ignore areas to the picture and paint them black in the mask:
    # black means "do not count this pixel". A second mask counts each
    # ignored pixel once, even if two areas overlap.
    areas = []
    ignored_mask = Image.new("L", canvas_size, 0)
    for area in ignore_areas or []:
        left = max(0, min(area.left, canvas_size[0]))
        top = max(0, min(area.top, canvas_size[1]))
        right = max(left, min(area.right, canvas_size[0]))
        bottom = max(top, min(area.bottom, canvas_size[1]))
        if right > left and bottom > top:
            clean = IgnoreArea(left, top, right, bottom, area.label)
            areas.append(clean)
            ImageDraw.Draw(mask).rectangle((left, top, right - 1, bottom - 1), fill=0)
            ImageDraw.Draw(ignored_mask).rectangle((left, top, right - 1, bottom - 1), fill=255)
    total_pixels = canvas_size[0] * canvas_size[1]
    ignored_pixels = _white_pixels(ignored_mask)

    # The strip the aligned after picture no longer covers is unknown, not
    # changed. Skip it, counting only the part an ignore area did not
    # already skip, so checked_pixels stays exact.
    alignment_border_pixels = 0
    if shift_x or shift_y:
        width, height = canvas_size
        strips = []
        if shift_x > 0:
            strips.append((width - shift_x, 0, width, height))
        elif shift_x < 0:
            strips.append((0, 0, -shift_x, height))
        if shift_y > 0:
            strips.append((0, height - shift_y, width, height))
        elif shift_y < 0:
            strips.append((0, 0, width, -shift_y))
        border_mask = Image.new("L", canvas_size, 0)
        for left, top, right, bottom in strips:
            ImageDraw.Draw(mask).rectangle((left, top, right - 1, bottom - 1), fill=0)
            ImageDraw.Draw(border_mask).rectangle((left, top, right - 1, bottom - 1), fill=255)
        # Border pixels that were not already ignored.
        border_only = ImageChops.subtract(border_mask, ignored_mask)
        alignment_border_pixels = _white_pixels(border_only)

    anti_alias_pixels = _suppress_anti_alias(mask, magnitude, threshold) if anti_alias else 0
    checked_pixels = total_pixels - ignored_pixels - alignment_border_pixels
    changed_pixels = _white_pixels(mask)
    boxes = _find_boxes(mask, magnitude)
    for box in boxes:
        box.page_percent = box.changed_pixels / checked_pixels * 100 if checked_pixels else 0.0
        box.severity = severity_for(box.page_percent)
    change_percent = changed_pixels / checked_pixels * 100 if checked_pixels else 0.0
    hash_before, hash_after = perceptual_hash(before), perceptual_hash(after)

    result = ComparisonResult(
        before_size=before_original.size,
        after_size=after_original.size,
        canvas_size=canvas_size,
        size_changed=before_original.size != after_original.size,
        changed_pixels=changed_pixels,
        total_pixels=total_pixels,
        change_percent=change_percent,
        boxes=boxes,
        ignore_noise_threshold=threshold,
        ignore_areas=areas,
        ignored_pixels=ignored_pixels,
        checked_pixels=checked_pixels,
        max_change_percent=max_change_percent,
        passed=None if max_change_percent is None else change_percent <= max_change_percent,
        ssim=compute_ssim(before, after),
        phash_before=hash_before,
        phash_after=hash_after,
        phash_distance=phash_distance(hash_before, hash_after),
        shift_x=shift_x,
        shift_y=shift_y,
        alignment_used=bool(align),
        anti_alias_pixels=anti_alias_pixels,
        alignment_border_pixels=alignment_border_pixels,
    )
    return result, before, after, draw_boxes(after, boxes, areas), make_heatmap(after, mask)

def draw_boxes(image: Image.Image, boxes: list[ChangeBox], ignore_areas: list[IgnoreArea] | None = None) -> Image.Image:
    """Draw numbered red boxes on a copy of the after screenshot."""
    marked = image.copy()
    draw = ImageDraw.Draw(marked, "RGBA")

    for area in ignore_areas or []:
        draw.rectangle((area.left, area.top, area.right - 1, area.bottom - 1),
                       fill=(37, 99, 235, 55), outline=(59, 130, 246, 255), width=3)
        draw.rectangle((area.left, area.top, min(area.right, area.left + 92), min(area.bottom, area.top + 22)), fill=(37, 99, 235, 255))
        draw.text((area.left + 5, area.top + 5), "IGNORED", fill="white")
    colours = {
        "High": (220, 38, 38, 255),
        "Medium": (234, 88, 12, 255),
        "Low": (202, 138, 4, 255),
    }
    for number, box in enumerate(boxes, start=1):
        colour = colours.get(box.severity, colours["Low"])
        wash = colour[:3] + (35,)
        draw.rectangle(
            (box.left, box.top, box.right - 1, box.bottom - 1),
            fill=wash,
            outline=colour,
            width=4,
        )
        label = f"{number} {box.severity.upper()}"
        label_width = 18 + (7 * len(label))
        label_top = max(0, box.top - 24)
        draw.rectangle(
            (box.left, label_top, box.left + label_width, label_top + 24),
            fill=colour,
        )
        draw.text((box.left + 6, label_top + 5), label, fill="white")

    return marked


def _image_as_data_url(image: Image.Image) -> str:
    """Put a picture inside the HTML file, so the report is one file."""
    buffer = io.BytesIO()
    image.save(buffer, format="PNG", optimize=True)
    encoded = base64.b64encode(buffer.getvalue()).decode("ascii")
    return f"data:image/png;base64,{encoded}"


def verdict(result: ComparisonResult) -> str:
    if not result.boxes:
        return "No clear visual change found."
    if result.change_percent < 1:
        return "A small visual change was found. Check the red boxes."
    if result.change_percent < 10:
        return "A clear visual change was found. Check every red box."
    return "A big visual change was found. This may be a new design, a moved page, or a serious bug."


def make_text_report(result: ComparisonResult) -> str:
    lines = [
        "VISUAL WEBSITE BUG DETECTOR",
        "===========================",
        "",
        verdict(result),
        "",
        f"Changed: {result.change_percent:.2f}% of the picture",
        f"Changed pixels: {result.changed_pixels:,} of {result.total_pixels:,}",
        f"Changed areas: {len(result.boxes)}",
        f"Before size: {result.before_size[0]} x {result.before_size[1]}",
        f"After size: {result.after_size[0]} x {result.after_size[1]}",
        f"Ignore-noise threshold: {result.ignore_noise_threshold} of 255",
    ]
    if result.max_change_percent is not None:
        lines.append(f"Pass/fail: {'PASS' if result.passed else 'FAIL'} "
                     f"(limit {result.max_change_percent:g}% changed)")
    if result.ignore_areas:
        lines.append(f"Ignored areas: {len(result.ignore_areas)} ({result.ignored_pixels:,} pixels skipped)")
        for area in result.ignore_areas:
            lines.append(f"  - {area.label}: x={area.left}, y={area.top}, "
                         f"width={area.right-area.left}, height={area.bottom-area.top}")
    if result.size_changed:
        lines.append("Warning: the screenshot size changed. Use the same size for a fair test.")

    lines.extend(["", "SIMILARITY EVIDENCE (plain maths, not AI)", "----------------------------------------"])
    if result.ssim is None:
        lines.append("SSIM: not measured")
    else:
        lines.append(f"SSIM: {result.ssim:.4f} (1.0000 means the downscaled grey "
                     "pictures match; lower means more structural difference)")
    if result.phash_before and result.phash_after:
        lines.append(f"pHash before: {result.phash_before}")
        lines.append(f"pHash after:  {result.phash_after}")
        lines.append(f"pHash distance: {result.phash_distance} of 64 bits differ "
                     "(broad grey shapes only; a small or flat colour change can score 0)")
    if result.alignment_used:
        lines.append(f"Alignment: after content had moved {result.shift_x:+d}px right, "
                     f"{result.shift_y:+d}px down; it was moved back before comparing"
                     + (f", and {result.alignment_border_pixels:,} edge pixels with no "
                        "after data were skipped" if result.alignment_border_pixels else ""))
    else:
        lines.append("Alignment: not used (nothing was moved)")
    lines.append(f"Anti-alias cleanup: {result.anti_alias_pixels:,} isolated moderate "
                 "edge pixels not counted")

    lines.extend(["", "RED BOXES", "---------"])
    if not result.boxes:
        lines.append("None.")
    for number, box in enumerate(result.boxes, start=1):
        lines.append(
            f"{number}. {box.severity} size, x={box.left}, y={box.top}, "
            f"width={box.width}, height={box.height}, "
            f"changed pixels={box.changed_pixels:,} ({box.page_percent:.2f}% of page)"
        )
        if box.evidence:
            lines.append(f"   {box.likely_type} -- {box.evidence}")

    lines.extend(
        [
            "",
            "HOW TO READ THIS",
            "----------------",
            "A red box means pixels changed. It does not prove there is a bug.",
            "'Likely text' and the other likely types are guesses from shape and",
            "density only. Nothing here reads words or understands the page.",
            "A person must look and decide: good change, bad change, or normal change.",
            "This is pixel comparison, not AI.",
            "",
        ]
    )
    return "\n".join(lines)


def make_html_report(
    result: ComparisonResult,
    before: Image.Image,
    after: Image.Image,
    marked: Image.Image,
    heatmap: Image.Image,
) -> str:
    if result.boxes:
        rows = "".join(
            "<tr>"
            f"<td>{number}</td>"
            f'<td><span class="badge {box.severity.lower()}">{box.severity}</span></td>'
            f"<td>{box.left}</td><td>{box.top}</td>"
            f"<td>{box.width}</td><td>{box.height}</td>"
            f"<td>{box.changed_pixels:,}</td><td>{box.page_percent:.2f}%</td>"
            f"<td>{box.density:.0%}</td><td>{box.colour_delta:.0f}/255</td>"
            f"<td>{html.escape(box.likely_type)}</td>"
            f'<td class="quiet">{html.escape(box.evidence)}</td></tr>'
            for number, box in enumerate(result.boxes, start=1)
        )
        box_table = f"""
        <div class="table-wrap"><table>
          <thead><tr><th>Box</th><th>Size level</th><th>X</th><th>Y</th><th>Width</th>
          <th>Height</th><th>Changed pixels</th><th>Of page</th><th>Density</th>
          <th>Colour change</th><th>Likely type</th><th>Evidence</th></tr></thead>
          <tbody>{rows}</tbody>
        </table></div>"""
    else:
        box_table = "<p>No red boxes.</p>"

    size_warning = ""
    if result.size_changed:
        size_warning = (
            '<p class="warning"><strong>Warning:</strong> the screenshot size changed. '
            "Use the same size for a fair test.</p>"
        )

    pass_banner = ""
    if result.max_change_percent is not None:
        word = "PASS" if result.passed else "FAIL"
        colour = "#22c55e" if result.passed else "#ef4444"
        pass_banner = (f'<p style="font-size:24px;font-weight:900;color:{colour}">{word}'
                       f' <span class="quiet" style="font-size:15px">limit '
                       f'{result.max_change_percent:g}% changed</span></p>')
    if result.ignore_areas:
        names = ", ".join(html.escape(a.label) for a in result.ignore_areas)
        pass_banner += f'<p class="quiet">Blue ignored areas were skipped: {names}.</p>'

    ssim_text = "not measured" if result.ssim is None else f"{result.ssim:.4f}"
    distance_text = ("not measured" if result.phash_distance is None
                     else f"{result.phash_distance} / 64 bits")
    if result.alignment_used:
        alignment_text = f"{result.shift_x:+d}px, {result.shift_y:+d}px"
        alignment_note = (
            f"Alignment was on: the after content had moved {result.shift_x:+d}px right "
            f"and {result.shift_y:+d}px down, so it was moved back before comparing"
            + (f" and {result.alignment_border_pixels:,} edge pixels with no after data "
               "were skipped" if result.alignment_border_pixels else "")
            + ". The pictures below are the aligned ones.")
    else:
        alignment_text = "not used"
        alignment_note = "Alignment was off, so nothing was moved."
    hash_rows = ""
    if result.phash_before and result.phash_after:
        hash_rows = (f'<p class="quiet">pHash before <code>{html.escape(result.phash_before)}'
                     f'</code><br>pHash after&nbsp; <code>{html.escape(result.phash_after)}'
                     "</code></p>")

    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Visual Website Bug Detector report</title>
<style>
  body {{ font-family: "Segoe UI", Arial, sans-serif; margin: 0; color: #f4f6fb;
    background: radial-gradient(900px 420px at 15% -5%, #14304a 0, transparent 60%),
      radial-gradient(800px 380px at 95% 0, #2a1a3d 0, transparent 55%), #0b0e14; }}
  main {{ max-width: 1100px; margin: auto; padding: 34px 18px 52px; }}
  h1 {{ font-size: 36px; margin-bottom: 8px; letter-spacing: -.02em; }}
  h2 {{ letter-spacing: -.01em; }}
  .big {{ font-size: 62px; font-weight: 800; color: #ffd166; margin: 18px 0 4px;
    text-shadow: 0 0 32px rgba(255,209,102,.25); }}
  .cards {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(165px, 1fr)); gap: 12px; }}
  .card, section {{ background: linear-gradient(180deg, #1d2331, #161b26);
    border: 1px solid #303849; border-radius: 16px; padding: 18px;
    box-shadow: 0 14px 34px rgba(0,0,0,.35); }}
  code {{ background: #0b0e14; border: 1px solid #303849; border-radius: 6px;
    padding: 2px 7px; color: #7dd3fc; font-size: 14px; }}
  .table-wrap {{ overflow-x: auto; }}
  .table-wrap table {{ min-width: 860px; }}
  tbody tr:hover {{ background: rgba(34,211,238,.06); }}
  section {{ margin-top: 18px; }}
  .label {{ color: #aeb8ca; font-size: 13px; text-transform: uppercase; letter-spacing: .08em; }}
  .value {{ font-size: 26px; font-weight: 700; margin-top: 6px; }}
  img {{ width: 100%; height: auto; border-radius: 10px; background: white; }}
  .two {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(300px, 1fr)); gap: 18px; }}
  table {{ width: 100%; border-collapse: collapse; }}
  th, td {{ text-align: left; padding: 10px; border-bottom: 1px solid #303849; }}
  .warning {{ color: #ffd166; }}
  .quiet {{ color: #aeb8ca; line-height: 1.6; }}
  .stage {{ position: relative; overflow: hidden; border-radius: 10px; line-height: 0; }}
  .stage img {{ border-radius: 0; }}
  .scanline {{ position: absolute; left: 0; right: 0; top: 0; height: 4px; pointer-events: none;
    background: #22d3ee; box-shadow: 0 0 18px 6px rgba(34,211,238,.85), 0 28px 34px rgba(34,211,238,.22);
    animation: scan 3.2s ease-in-out infinite alternate; }}
  .scanline.off {{ display: none; }}
  @keyframes scan {{ from {{ top: 0; }} to {{ top: calc(100% - 4px); }} }}
  @media (prefers-reduced-motion: reduce) {{ .scanline {{ animation: none; }} }}
  .compare {{ position: relative; overflow: hidden; border-radius: 10px; line-height: 0; user-select: none; }}
  .compare .before-img {{ position: absolute; inset: 0; height: 100%; object-fit: cover;
    clip-path: inset(0 50% 0 0); }}
  .divider {{ position: absolute; top: 0; bottom: 0; left: 50%; width: 4px; margin-left: -2px;
    background: #22d3ee; box-shadow: 0 0 14px rgba(34,211,238,.9); pointer-events: none; }}
  .tag {{ position: absolute; top: 12px; padding: 6px 10px; border-radius: 999px; line-height: 1;
    background: rgba(5,7,13,.82); color: white; font-size: 13px; font-weight: 700; pointer-events: none; }}
  .tag.left {{ left: 12px; }} .tag.right {{ right: 12px; }}
  input[type=range] {{ width: 100%; height: 36px; accent-color: #22d3ee; }}
  button {{ background: #22d3ee; color: #06202a; border: 0; border-radius: 999px;
    padding: 10px 16px; font-weight: 800; cursor: pointer; }}
  .badge {{ padding: 4px 9px; border-radius: 999px; color: white; font-size: 12px; font-weight: 800; }}
  .badge.high {{ background: #dc2626; }} .badge.medium {{ background: #ea580c; }}
  .badge.low {{ background: #ca8a04; }}
  .live {{ display: inline-block; width: 10px; height: 10px; border-radius: 50%; background: #22c55e;
    box-shadow: 0 0 12px #22c55e; animation: pulse 1.2s infinite alternate; }}
  @keyframes pulse {{ from {{ opacity: .35; }} to {{ opacity: 1; }} }}
</style>
</head>
<body>
<main>
  <div class="label">Python pixel comparison &middot; not AI</div>
  <h1>Visual Website Bug Detector</h1>
  <p>{html.escape(verdict(result))}</p>
  <div class="big">{result.change_percent:.2f}%</div>
  <p class="quiet">of the checked picture changed</p>
  {pass_banner}
  {size_warning}

  <div class="cards">
    <div class="card"><div class="label">Changed areas</div><div class="value">{len(result.boxes)}</div></div>
    <div class="card"><div class="label">Changed pixels</div><div class="value">{result.changed_pixels:,}</div></div>
    <div class="card"><div class="label">Before</div><div class="value">{result.before_size[0]} &times; {result.before_size[1]}</div></div>
    <div class="card"><div class="label">After</div><div class="value">{result.after_size[0]} &times; {result.after_size[1]}</div></div>
    <div class="card"><div class="label">Ignore noise</div><div class="value">{result.ignore_noise_threshold} / 255</div></div>
    <div class="card"><div class="label">SSIM similarity</div><div class="value">{ssim_text}</div></div>
    <div class="card"><div class="label">pHash distance</div><div class="value">{distance_text}</div></div>
    <div class="card"><div class="label">Alignment shift</div><div class="value">{alignment_text}</div></div>
    <div class="card"><div class="label">Anti-alias pixels skipped</div><div class="value">{result.anti_alias_pixels:,}</div></div>
  </div>

  <section>
    <h2>Similarity evidence</h2>
    <p class="quiet"><strong>SSIM {ssim_text}</strong> &mdash; windowed structural similarity
    on downscaled grey copies. 1.0000 means those grey copies match; lower means more
    structural difference. It can miss a colour-only change with the same brightness.</p>
    <p class="quiet"><strong>pHash distance {distance_text}</strong> &mdash; a 64-bit DCT
    perceptual hash of the broad grey shapes. A small button, one wrong price or a flat
    colour change can score 0, so it never replaces the pixel check above.</p>
    {hash_rows}
    <p class="quiet">{alignment_note} Anti-alias cleanup skipped
    {result.anti_alias_pixels:,} isolated, moderate edge pixels; strong or grouped
    changes are never skipped. All of this is plain maths, not AI, and none of it
    proves a bug.</p>
  </section>

  <section>
    <h2><span class="live"></span> Live scan: numbered bug boxes</h2>
    <p class="quiet">The blue line is only an animation to guide your eyes. Python already did the real pixel check before this page opened.</p>
    <div class="stage">
      <img src="{_image_as_data_url(marked)}" alt="After screenshot with numbered boxes around changed areas">
      <div class="scanline" id="scanline"></div>
    </div>
    <p><button type="button" id="scanButton">Pause scan</button></p>
  </section>

  <section>
    <h2>Drag it: before / after</h2>
    <p class="quiet">Move the slider. Left side is before. Right side is after.</p>
    <div class="compare" id="compare">
      <img src="{_image_as_data_url(after)}" alt="After screenshot">
      <img class="before-img" id="beforeImage" src="{_image_as_data_url(before)}" alt="Before screenshot">
      <div class="divider" id="divider"></div>
      <span class="tag left">BEFORE</span><span class="tag right">AFTER</span>
    </div>
    <input id="compareSlider" type="range" min="0" max="100" value="50" aria-label="Before and after slider">
  </section>

  <section>
    <h2>Heatmap: where the page burned</h2>
    <p class="quiet">Yellow and red mean many pixels changed there. Dark means no clear change.</p>
    <img src="{_image_as_data_url(heatmap)}" alt="Heatmap of changed pixels">
  </section>

  <section>
    <h2>Red box list</h2>
    {box_table}
    <p class="quiet">X means how far from the left. Y means how far from the top.
    High, Medium and Low mean <strong>size only</strong>, not importance. A tiny wrong price can matter more than a huge banner.
    Density is how much of the box changed. "Likely text" and the other likely types are
    careful guesses from shape and density only &mdash; nothing here reads words.</p>
  </section>

  <section>
    <h2>Honest limit</h2>
    <p class="quiet">A red box only means pixels changed. It does not prove there is a bug.
    Dates, adverts, moving pictures and a page scrolled to a different place can all make red boxes.
    A person must decide if the change is good, bad, or normal.</p>
  </section>
</main>
<script>
  const slider = document.getElementById('compareSlider');
  const beforeImage = document.getElementById('beforeImage');
  const divider = document.getElementById('divider');
  function moveSlider() {{
    const value = Number(slider.value);
    beforeImage.style.clipPath = 'inset(0 ' + (100 - value) + '% 0 0)';
    divider.style.left = value + '%';
  }}
  slider.addEventListener('input', moveSlider);
  moveSlider();

  const scanline = document.getElementById('scanline');
  const scanButton = document.getElementById('scanButton');
  scanButton.addEventListener('click', function () {{
    const off = scanline.classList.toggle('off');
    scanButton.textContent = off ? 'Start scan' : 'Pause scan';
  }});
</script>
</body>
</html>
"""


def make_junit_report(result: ComparisonResult, name: str = "visual_comparison") -> str:
    """JUnit XML for a test runner or CI: one test case, honest verdict.

    There is a <failure> only when a pass/fail limit was set and the change
    went over it. With no limit there is nothing to fail against, so the
    case passes and the numbers are in <system-out> for a person to read.
    """
    failed = result.passed is False
    suite = ET.Element("testsuite", {
        "name": "visual-qa-detector", "tests": "1",
        "failures": "1" if failed else "0", "errors": "0", "skipped": "0",
    })
    case = ET.SubElement(suite, "testcase",
                         {"classname": "visual_qa", "name": str(name)})
    if failed:
        failure = ET.SubElement(case, "failure", {
            "message": (f"{result.change_percent:.2f}% of the checked picture changed, "
                        f"over the {result.max_change_percent:g}% limit"),
            "type": "VisualChangeOverLimit",
        })
        failure.text = make_text_report(result)
    out = ET.SubElement(case, "system-out")
    out.text = make_text_report(result)
    ET.indent(suite, space="  ")
    return ET.tostring(suite, encoding="unicode", xml_declaration=True) + "\n"


def save_report(
    before_path: str | Path,
    after_path: str | Path,
    output_folder: str | Path,
    threshold: int = PIXEL_THRESHOLD,
    ignore_areas: list[IgnoreArea] | None = None,
    max_change_percent: float | None = None,
    *,
    align: bool = False,
    anti_alias: bool = True,
) -> tuple[ComparisonResult, Path]:
    """Compare two screenshots and save HTML, text, JSON, JUnit XML and pictures."""
    result, before, after, marked, heatmap = compare_images(
        before_path, after_path, threshold, ignore_areas, max_change_percent,
        align=align, anti_alias=anti_alias,
    )
    output = Path(output_folder)
    output.mkdir(parents=True, exist_ok=True)
    marked.save(output / "marked-changes.png")
    heatmap.save(output / "heatmap.png")
    (output / "report.html").write_text(
        make_html_report(result, before, after, marked, heatmap), encoding="utf-8"
    )
    (output / "report.txt").write_text(make_text_report(result), encoding="utf-8")
    (output / "result.json").write_text(
        json.dumps(asdict(result), indent=2), encoding="utf-8"
    )
    (output / "junit.xml").write_text(make_junit_report(result), encoding="utf-8")
    return result, output / "report.html"


# -------------------------------------------------------------------- config
CONFIG_KEYS = {"threshold", "max_change", "align", "anti_alias", "ignore", "out"}


def _config_ignore(item) -> IgnoreArea:
    """One ignore entry: 'x,y,width,height[:Label]' or a table/dict."""
    if isinstance(item, str):
        return parse_ignore_area(item)
    if isinstance(item, dict):
        unknown = set(item) - {"x", "y", "width", "height", "label"}
        if unknown or not {"x", "y", "width", "height"} <= set(item):
            raise ValueError("Each ignore table needs x, y, width and height, "
                             "with an optional label, and nothing else.")
        return IgnoreArea.from_xywh(item["x"], item["y"], item["width"], item["height"],
                                    item.get("label", "Ignored area"))
    raise ValueError("Ignore entries must be 'x,y,width,height[:Label]' text "
                     "or a table with x, y, width and height.")


def load_config(path: str | Path) -> dict:
    """Read a .json or .toml config file and check it properly.

    Allowed keys: threshold, max_change, align, anti_alias, ignore, out.
    Example TOML:

        threshold = 30
        max_change = 1.0
        align = true
        ignore = ["0,0,1366,90:Banner"]

    An unknown key is an error, not silently ignored, so a typo like
    "treshold" cannot quietly change what a test really checked.
    Returns a dict with ignore already turned into IgnoreArea objects.
    """
    path = Path(path)
    suffix = path.suffix.lower()
    if suffix == ".json":
        data = json.loads(path.read_text(encoding="utf-8"))
    elif suffix == ".toml":
        try:
            import tomllib
        except ModuleNotFoundError as error:  # Python before 3.11
            raise ValueError("TOML config needs Python 3.11 or newer. "
                             "Use a .json config instead.") from error
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    else:
        raise ValueError("Config file must end in .json or .toml.")
    if not isinstance(data, dict):
        raise ValueError("Config file must hold settings like threshold = 30.")
    unknown = set(data) - CONFIG_KEYS
    if unknown:
        raise ValueError(f"Unknown config setting(s): {', '.join(sorted(unknown))}. "
                         f"Allowed: {', '.join(sorted(CONFIG_KEYS))}.")
    config = {}
    if "threshold" in data:
        if isinstance(data["threshold"], bool) or not isinstance(data["threshold"], int):
            raise ValueError("Config threshold must be a whole number from 0 to 254.")
        config["threshold"] = data["threshold"]
    if "max_change" in data:
        if isinstance(data["max_change"], bool) or not isinstance(data["max_change"], (int, float)):
            raise ValueError("Config max_change must be a number, like 1 or 0.5.")
        config["max_change"] = float(data["max_change"])
    for key in ("align", "anti_alias"):
        if key in data:
            if not isinstance(data[key], bool):
                raise ValueError(f"Config {key} must be true or false.")
            config[key] = data[key]
    if "out" in data:
        if not isinstance(data["out"], str) or not data["out"]:
            raise ValueError("Config out must be a folder name.")
        config["out"] = data["out"]
    if "ignore" in data:
        if not isinstance(data["ignore"], list):
            raise ValueError('Config ignore must be a list, like ["0,0,1366,90:Banner"].')
        config["ignore"] = [_config_ignore(item) for item in data["ignore"]]
    return config


def main(argv: list[str] | None = None) -> int:
    """Command line. Exit codes: 0 pass or no limit, 1 limit failed,
    2 usage, file or config error (with a plain message, no traceback)."""
    parser = argparse.ArgumentParser(
        description="Compare two website screenshots and box what changed.",
        epilog="Exit codes: 0 = pass or no limit, 1 = pass/fail limit failed, "
               "2 = usage, file or config error.",
    )
    parser.add_argument("before", help="Before screenshot, for example before.png")
    parser.add_argument("after", help="After screenshot, for example after.png")
    parser.add_argument(
        "--out", default=None,
        help="Folder for the report (default: visual-qa-report)",
    )
    parser.add_argument(
        "--threshold", "--ignore-noise", dest="threshold", type=int, default=None,
        help="Ignore-noise level 0-254. Higher ignores more small colour changes (default: 30)",
    )
    parser.add_argument("--ignore", action="append", default=[], metavar="X,Y,W,H[:LABEL]",
                        help="Skip an area, for example --ignore 0,0,1366,90:Banner. "
                             "Can be used more than once, and adds to any config list.")
    parser.add_argument("--max-change", type=float, default=None, metavar="PERCENT",
                        help="Pass if this percent or less changed, for example --max-change 1")
    parser.add_argument("--align", action=argparse.BooleanOptionalAction, default=None,
                        help="First correct one small whole-page shift, up to "
                             f"{MAX_ALIGN_SHIFT} pixels each way (--no-align turns it off)")
    parser.add_argument("--anti-alias", action=argparse.BooleanOptionalAction, default=None,
                        help="Skip isolated moderate edge pixels; this is the default. "
                             "--no-anti-alias counts every changed pixel")
    parser.add_argument("--config", default=None, metavar="FILE",
                        help="JSON or TOML settings file: threshold, max_change, align, "
                             "anti_alias, ignore, out. Command-line settings win.")
    try:
        args = parser.parse_args(argv)
    except SystemExit as exit_request:  # argparse usage error (2) or --help (0)
        return int(exit_request.code or 0)

    try:
        config = load_config(args.config) if args.config else {}
        ignore_areas = config.get("ignore", []) + [parse_ignore_area(a) for a in args.ignore]
        result, report_path = save_report(
            args.before, args.after,
            args.out if args.out is not None else config.get("out", "visual-qa-report"),
            args.threshold if args.threshold is not None
            else config.get("threshold", PIXEL_THRESHOLD),
            ignore_areas,
            args.max_change if args.max_change is not None else config.get("max_change"),
            align=args.align if args.align is not None else config.get("align", False),
            anti_alias=(args.anti_alias if args.anti_alias is not None
                        else config.get("anti_alias", True)),
        )
    except (OSError, ValueError) as error:
        print(f"Error: {error}", file=sys.stderr)
        return 2

    print(verdict(result))
    print(f"Changed: {result.change_percent:.2f}%")
    print(f"Changed areas: {len(result.boxes)}")
    if result.ssim is not None:
        print(f"SSIM: {result.ssim:.4f}   pHash distance: {result.phash_distance}/64")
    if result.alignment_used:
        print(f"Alignment shift: {result.shift_x:+d}px right, {result.shift_y:+d}px down")
    if result.passed is not None:
        print("PASS" if result.passed else "FAIL")
    print(f"Open this report: {report_path}")
    return 1 if result.passed is False else 0


if __name__ == "__main__":
    raise SystemExit(main())
