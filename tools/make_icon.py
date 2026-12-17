"""Draws the TM1 Migration Manager icon: two database cylinders with an arrow from Source to Target."""
# Run with any Python that has Pillow (it is not a dependency of the app):  python tools/make_icon.py
from pathlib import Path

from PIL import Image, ImageDraw

OUT = Path(__file__).resolve().parents[1] / "src" / "tm1_migration" / "assets"

def draw(size: int) -> Image.Image:
    S = 1024
    im = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    d = ImageDraw.Draw(im)
    d.rounded_rectangle([24, 24, S - 24, S - 24], radius=200, fill=(30, 41, 59, 255))  # slate-800

    def cylinder(cx, top, w, h, body, cap):
        r = w // 2
        e = int(w * 0.28)  # ellipse height
        d.rectangle([cx - r, top + e // 2, cx + r, top + h], fill=body)
        d.ellipse([cx - r, top + h - e // 2, cx + r, top + h + e // 2], fill=body)
        for k in (0.36, 0.68):  # band lines
            y = top + int(h * k)
            d.arc([cx - r, y - e // 2, cx + r, y + e // 2], 0, 180, fill=cap, width=18)
        d.ellipse([cx - r, top, cx + r, top + e], fill=cap)

    cylinder(290, 250, 300, 470, (59, 130, 246, 255), (147, 197, 253, 255))   # Source: blue
    cylinder(734, 250, 300, 470, (20, 184, 166, 255), (153, 246, 228, 255))   # Target: teal
    # arrow across the middle
    y = 520
    dark = (30, 41, 59, 255)  # a dark rim so the arrow reads at 16 px
    d.rounded_rectangle([306, y - 70, 650, y + 70], radius=70, fill=dark)
    d.polygon([(590, y - 168), (832, y), (590, y + 168)], fill=dark)
    d.rounded_rectangle([330, y - 46, 640, y + 46], radius=46, fill=(255, 255, 255, 255))
    d.polygon([(610, y - 130), (790, y), (610, y + 130)], fill=(255, 255, 255, 255))
    return im.resize((size, size), Image.LANCZOS)

big = draw(256)
big.save(str(OUT / "tm1mm.png"))
big.save(str(OUT / "tm1mm.ico"), sizes=[(16, 16), (24, 24), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)])

