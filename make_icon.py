"""Draws kaggle_monitor.ico: a blue rounded square with a white K and three quota bars."""
from pathlib import Path
from PIL import Image, ImageDraw, ImageFont

S = 256
img = Image.new("RGBA", (S, S), (0, 0, 0, 0))
d = ImageDraw.Draw(img)
d.rounded_rectangle((8, 8, S - 8, S - 8), radius=48, fill=(32, 190, 255))
try:
    font = ImageFont.truetype("arialbd.ttf", 150)
except OSError:
    font = ImageFont.load_default()
d.text((40, 20), "K", font=font, fill="white")
for i, h in enumerate((60, 100, 140)):
    x = 160 + i * 28
    d.rounded_rectangle((x, 220 - h, x + 18, 220), radius=5, fill=(255, 255, 255, 230))
here = Path(__file__).parent
img.save(here / "kaggle_monitor.ico",
         sizes=[(16, 16), (24, 24), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)])
# Phone home-screen icons: full-bleed square so iOS/Android can apply their own mask.
square = Image.new("RGBA", (S, S), (32, 190, 255))
square.alpha_composite(img)
for size in (192, 512):
    square.resize((size, size), Image.LANCZOS).save(here / f"icon-{size}.png")
