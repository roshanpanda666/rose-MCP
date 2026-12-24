"""Click verification for clicks aimed by OCR or Jarvis (not exact accessibility-tree boxes).

Ported in idea from Open Skydive: desktop/capture.mjs inspectTarget / compareEvidence and desktop/ocr.mjs
verifyOcrClick.

Before the click: the pixels around the target must be the ones OCR read. If they changed, the target is
re-located (Jarvis: its newest frame; plain OCR: a fresh OCR of a small crop) and the click is cancelled if it
moved more than ~2 px (OCR rounding allowed). The target area must be stable between the read and the click (not
moving or covered by a popup in between) and textured (a label, not blank background).

After the click: a downscaled before/after comparison (outer 8% of each edge ignored, like clocks and panels)
says whether the target area changed, the page body changed, or nothing visibly changed. That is reported to
the model so it can retry or tell the user. ROSE never retries a click by itself.

Frames are only held in memory for the length of one click.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from PIL.Image import Image as PILImage

TARGET_RADIUS = 14  # screen px around the click point checked for blank/obscured (inside the preview ring)
STABLE_DELTA = 24  # a pixel moved between the two frames: some channel changed this much
STABLE_SHARE = 0.03  # more than this share of the target area moved: covered or still moving
EDGE_DELTA = 48  # neighbouring pixels this different = an edge (text has many)
MIN_EDGES = 4
BODY_FRACTION = 0.09
TARGET_FRACTION = 0.035


def _crop(img: PILImage, x: int, y: int, r: int) -> PILImage:
    return img.crop((max(0, x - r), max(0, y - r), min(img.width, x + r + 1), min(img.height, y + r + 1))).convert("RGB")


def inspect_target(before: PILImage, after: PILImage, x: int, y: int, radius: int = TARGET_RADIUS) -> dict:
    """{ok, why}: the area around (x, y) is the same in both frames and has text-like edges."""
    from PIL import ImageChops

    a, b = _crop(before, x, y, radius), _crop(after, x, y, radius)
    if a.size != b.size or a.width < 4 or a.height < 4:
        return {"ok": False, "why": "the target is off-screen"}
    r, g, bl = ImageChops.difference(a, b).split()
    moved = ImageChops.lighter(ImageChops.lighter(r, g), bl).point(lambda v: 255 if v >= STABLE_DELTA else 0)
    if moved.histogram()[255] > STABLE_SHARE * a.width * a.height:
        return {"ok": False, "why": "the target area changed just before the click (moving, or covered by a popup)"}
    gray = b.convert("L")
    w, h = gray.size
    px = gray.load()
    horiz = sum(1 for yy in range(h) for xx in range(1, w) if abs(px[xx, yy] - px[xx - 1, yy]) >= EDGE_DELTA)
    vert = sum(1 for yy in range(1, h) for xx in range(w) if abs(px[xx, yy] - px[xx, yy - 1]) >= EDGE_DELTA)
    if horiz < MIN_EDGES or vert < MIN_EDGES:
        return {"ok": False, "why": "the target area is blank (no text there any more)"}
    return {"ok": True, "why": ""}


def area_stable(before: PILImage, after: PILImage, x: int, y: int, radius: int = TARGET_RADIUS * 2,
                share: float = STABLE_SHARE) -> bool:
    """The pixels around (x, y) are the same in both frames (nothing moving or fading there)."""
    from PIL import ImageChops

    a, b = _crop(before, x, y, radius), _crop(after, x, y, radius)
    if a.size != b.size or a.width < 4 or a.height < 4:
        return False
    r, g, bl = ImageChops.difference(a, b).split()
    moved = ImageChops.lighter(ImageChops.lighter(r, g), bl).point(lambda v: 255 if v >= STABLE_DELTA else 0)
    return moved.histogram()[255] <= share * a.width * a.height


def compare_click(before: PILImage, after: PILImage, x: int, y: int) -> dict:
    """{changed, target, body}: did the click visibly do anything? Downscaled, outer 8% ignored for the body."""
    from PIL import ImageChops

    from rose.jarvis import DELTA, EDGE, visual_evidence

    eb, ea = visual_evidence(before), visual_evidence(after)
    if eb is None or ea is None or eb.source != ea.source:
        return {"changed": True, "target": False, "body": True}
    w, h = ea.width, ea.height
    r, g, b = ImageChops.difference(eb.image, ea.image).split()
    mask = ImageChops.lighter(ImageChops.lighter(r, g), b).point(lambda v: 255 if v >= DELTA else 0)
    changed = mask.histogram()[255]
    cx, cy = round(x * (w - 1) / max(1, eb.source[0] - 1)), round(y * (h - 1) / max(1, eb.source[1] - 1))
    rad = max(4, round(min(w, h) * 0.04))
    area = (max(0, cx - rad), max(0, cy - rad), min(w, cx + rad + 1), min(h, cy + rad + 1))
    local = (area[2] - area[0]) * (area[3] - area[1])
    near = mask.crop(area).histogram()[255] if local > 0 else 0
    target = near >= max(6, local * TARGET_FRACTION)
    x0, y0, x1, y1 = int(w * EDGE), int(h * EDGE), w - int(w * EDGE), h - int(h * EDGE)
    content = mask.crop((x0, y0, x1, y1)).histogram()[255]
    pixels = w * h
    bins = 0
    for i in range(4):
        for j in range(4):
            bx0, by0 = x0 + (x1 - x0) * j // 4, y0 + (y1 - y0) * i // 4
            bx1, by1 = x0 + (x1 - x0) * (j + 1) // 4, y0 + (y1 - y0) * (i + 1) // 4
            if mask.crop((bx0, by0, bx1, by1)).histogram()[255] >= pixels * 0.003:
                bins += 1
    body = content >= BODY_FRACTION * pixels and bins >= 4
    return {"changed": changed >= 6, "target": target, "body": body}


def watch(before: tuple, grab, x: int, y: int, max_s: float) -> dict:
    """compare_click against fresh frames until something changed (usually the next frame or two), at most max_s.
    before / grab(): (image, screen offset); x, y: the click in screen px. A window that opened or moved (another
    frame size or offset) counts as a change."""
    import time

    end = time.monotonic() + max_s
    while True:
        now = grab()
        if now is None or now[1] != before[1] or now[0].size != before[0].size:
            return {"changed": True, "target": False, "body": True}
        px, py = x - now[1][0], y - now[1][1]
        effect = compare_click(before[0], now[0], px, py)
        if not effect["changed"] and not area_stable(before[0], now[0], px, py, radius=40, share=0.01):
            effect = {"changed": True, "target": True, "body": False}  # too small for the thumbnail
        if effect["changed"] or time.monotonic() >= end:
            return effect
        time.sleep(0.015)


def effect_note(effect: dict | None) -> str:
    if effect is None:
        return ""
    if effect["body"]:
        return " Effect: the page changed."
    if effect["target"]:
        return " Effect: the clicked control changed."
    if effect["changed"]:
        return " Effect: something small changed on screen."
    return (" Effect: NOTHING visibly changed: the click may not have worked. Check (jarvis_look/ui_read) "
            "before retrying; ROSE does not retry by itself.")


def relocate_ocr(img: PILImage, cand: dict, target: list[str], box: tuple[int, int] = (260, 70)) -> dict | None:
    """Fresh OCR of a small crop around an OCR candidate: the best match's screen centre, or None."""
    from rose import jarvis
    from rose.tools.pointer import _norm, _score

    x, y = int(cand["x"]), int(cand["y"])
    x0, y0 = max(0, x - box[0]), max(0, y - box[1])
    x1, y1 = min(img.width, x + box[0]), min(img.height, y + box[1])
    crop = img.crop((x0, y0, x1, y1))
    gray, scale, _ = jarvis._ocr_input(crop)
    boxes = jarvis.recognize(gray, scale, (x0, y0), prescaled=scale)
    best, best_sc = None, 0.0
    for c in jarvis.word_candidates(boxes, target):
        sc = _score(target, _norm(c["text"]))
        if sc > best_sc:
            best, best_sc = c, sc
    return best if best_sc >= 0.8 else None


def moved(a: dict, b: dict | None, tolerance: int) -> bool:
    return b is None or abs(a["x"] - b["x"]) > tolerance or abs(a["y"] - b["y"]) > tolerance
