"""App icon, drawn with Pillow so no image files need to ship."""

import math

from PIL import Image, ImageDraw

ACCENT = (46, 125, 160)
STATE_COLORS = {
    "learning": (110, 130, 150),
    "ok": (46, 140, 87),
    "notice": (214, 150, 30),
    "warning": (214, 100, 40),
    "paused": (150, 150, 150),
}


def make_icon(size=64, state=None):
    """A rounded square with a small wave trace; an optional status dot in the corner."""
    scale = 4  # draw large, then downsample for smooth edges
    s = size * scale
    img = Image.new("RGBA", (s, s), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    d.rounded_rectangle((0, 0, s - 1, s - 1), radius=s // 5, fill=ACCENT)
    points = []
    for i in range(41):
        x = s * (0.15 + 0.7 * i / 40)
        y = s * (0.5 + 0.18 * math.sin(i / 40 * 4 * math.pi) * math.exp(-((i - 20) / 14) ** 2))
        points.append((x, y))
    d.line(points, fill=(255, 255, 255), width=max(2, s // 14), joint="curve")
    if state in STATE_COLORS:
        r = s * 0.17
        cx = cy = s - r - s * 0.04
        d.ellipse((cx - r - s * 0.03, cy - r - s * 0.03, cx + r + s * 0.03, cy + r + s * 0.03), fill=(255, 255, 255))
        d.ellipse((cx - r, cy - r, cx + r, cy + r), fill=STATE_COLORS[state])
    return img.resize((size, size), Image.LANCZOS)


def write_ico(path):
    make_icon(256).save(path, sizes=[(16, 16), (24, 24), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)])
