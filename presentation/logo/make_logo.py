# Khalass logo: blue Carbon square, white "K" whose lower leg is green ("paid").
import math, sys
from pathlib import Path
from PIL import Image, ImageDraw, ImageFont
OUT = Path(sys.argv[1]); S = 4  # supersampling
BLUE, GREEN, INK, WHITE = "#0f62fe", "#42be65", "#161616", "#ffffff"
TOP, BOT, T = 120, 392, 58
BAR = (150, 150 + T)
ARM = ((BAR[1] - 120, 286 + 120 * 1.32), (372, 64))  # starts inside the bar, clipped at its left edge
LEG = ((262, 238), (406, 432))

def thick(p, q, t):
    (x1, y1), (x2, y2) = p, q; d = math.hypot(x2 - x1, y2 - y1)
    nx, ny = -(y2 - y1) / d * t / 2, (x2 - x1) / d * t / 2
    return [(x1 + nx, y1 + ny), (x2 + nx, y2 + ny), (x2 - nx, y2 - ny), (x1 - nx, y1 - ny)]

def icon(size=512):
    im = Image.new("RGBA", (512 * S, 512 * S), (0, 0, 0, 0)); d = ImageDraw.Draw(im)
    d.rectangle([0, 0, 512 * S, 512 * S], fill=BLUE)
    shapes = Image.new("RGBA", im.size, (0, 0, 0, 0)); sd = ImageDraw.Draw(shapes)
    sd.polygon([(x * S, y * S) for x, y in thick(*LEG, T)], fill=GREEN)
    sd.polygon([(x * S, y * S) for x, y in thick(*ARM, T)], fill=WHITE)
    sd.rectangle([BAR[0] * S, 0, BAR[1] * S, 512 * S], fill=WHITE)
    band = Image.new("L", im.size, 0); ImageDraw.Draw(band).rectangle([BAR[0] * S, TOP * S, 512 * S, BOT * S], fill=255)
    im.paste(shapes, (0, 0), Image.composite(shapes, Image.new("RGBA", im.size), band).getchannel("A"))
    return im.resize((size, size), Image.LANCZOS)

def wordmark(color, bg=None):
    h = 512; font = ImageFont.truetype("C:/Windows/Fonts/seguisb.ttf", 300 * S)
    tw = int(font.getlength("Khalass")) // S
    W = 512 + 96 + tw + 40
    im = Image.new("RGBA", (W * S, h * S), bg or (0, 0, 0, 0))
    im.paste(icon(512 * S), (0, 0))
    d = ImageDraw.Draw(im); asc, desc = font.getmetrics()
    d.text(((512 + 96) * S, (h * S - (asc - desc // 2)) // 2 - 18 * S), "Khalass", font=font, fill=color)
    return im.resize((W, h), Image.LANCZOS)

icon(512).save(OUT / "khalass-icon-512.png")
icon(64).save(OUT / "favicon-64.png")
wordmark(INK).save(OUT / "khalass-logo.png")
wordmark(WHITE, "#161616").save(OUT / "khalass-logo-dark.png")

svg_poly = lambda pts, c: '<polygon points="%s" fill="%s"/>' % (" ".join(f"{x:.1f},{y:.1f}" for x, y in pts), c)
mark = f'''<rect width="512" height="512" fill="{BLUE}"/>
<g clip-path="url(#band)">{svg_poly(thick(*LEG, T), GREEN)}
{svg_poly(thick(*ARM, T), WHITE)}
<rect x="{BAR[0]}" y="0" width="{T}" height="512" fill="{WHITE}"/></g>'''
clip = f'<defs><clipPath id="band"><rect x="{BAR[0]}" y="{TOP}" width="{512 - BAR[0]}" height="{BOT - TOP}"/></clipPath></defs>'
(OUT / "khalass-icon.svg").write_text(f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 512 512">{clip}{mark}</svg>\n', encoding="utf-8")
(OUT / "khalass-logo.svg").write_text(f'''<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 1680 512">{clip}{mark}
<text x="608" y="352" font-family="'IBM Plex Sans','Segoe UI',Arial,sans-serif" font-weight="600" font-size="300" fill="{INK}">Khalass</text></svg>\n''', encoding="utf-8")
print("ok")
