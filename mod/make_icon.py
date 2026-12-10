r"""Game bar icon of the Dashboard: two gold screens (the back one dimmed, the front one with a chart) on a night blue
rounded square with a gold frame, the look of Layer Control's icon (_LAYER_CONTROL/tools/make_icon.py), its neighbour
in the game bar.

    python mod/make_icon.py

Writes dashboard_export/icons/dashboard.tga (32 px) and dashboard@2x.tga (64 px; the game picks it on high-DPI screens).
"""
from pathlib import Path
from PIL import Image, ImageDraw

GOLD = (245, 186, 46, 255)
GOLD_DIM = (245, 186, 46, 150)
NIGHT = (14, 19, 29, 255)


def draw(size):
    s = size * 8  # drawn large, then shrunk for clean edges
    im = Image.new("RGBA", (s, s), (0, 0, 0, 0))
    d = ImageDraw.Draw(im)
    r = s * 0.22
    d.rounded_rectangle((0, 0, s - 1, s - 1), radius=r, fill=NIGHT)
    d.rounded_rectangle((s * 0.03, s * 0.03, s * 0.97, s * 0.97), radius=r * 0.9, outline=GOLD, width=int(s * 0.045))
    w = int(s * 0.055)
    # back screen: outline, dimmed
    d.rounded_rectangle((s * 0.40, s * 0.22, s * 0.80, s * 0.50), radius=s * 0.03, outline=GOLD_DIM, width=w)
    # front screen: filled gold with a dark chart line, on a stand
    d.rounded_rectangle((s * 0.18, s * 0.36, s * 0.62, s * 0.66), radius=s * 0.03, fill=GOLD)
    d.line([(s * 0.25, s * 0.58), (s * 0.34, s * 0.49), (s * 0.42, s * 0.54), (s * 0.55, s * 0.43)], fill=NIGHT, width=w, joint="curve")
    d.line([(s * 0.40, s * 0.66), (s * 0.40, s * 0.75)], fill=GOLD, width=w)
    d.line([(s * 0.29, s * 0.77), (s * 0.51, s * 0.77)], fill=GOLD, width=w)
    return im.resize((size, size), Image.LANCZOS)


if __name__ == "__main__":
    out = Path(__file__).parent / "tf3_dashboard_export" / "content" / "dashboard_export" / "icons"
    draw(32).save(out / "dashboard.tga")
    draw(64).save(out / "dashboard@2x.tga")
    draw(128).save(Path(r"C:\Users\Administrator\AppData\Local\Temp\mammouth\dw_new.png"))
    print("wrote", out)
