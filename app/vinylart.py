"""Plattenhüllen-Look für KI-Cover: Das KI-Bild wird zur Hülle, daneben schaut eine echte
Schallplatte heraus (Rillen, Glanz, Label mit dem Motiv). So ist garantiert eine Schallplatte im Bild."""
from __future__ import annotations

import io

from PIL import Image, ImageDraw, ImageFilter, ImageOps

SIZE = 1200


def _vinyl(d: int, art: Image.Image) -> Image.Image:
    """Schallplatte mit Rillen, Glanzlicht und rundem Label aus dem Motiv."""
    ss = 2   # Supersampling für weiche Kanten
    D = d * ss
    disc = Image.new("RGBA", (D, D), (0, 0, 0, 0))
    dr = ImageDraw.Draw(disc)
    dr.ellipse((0, 0, D - 1, D - 1), fill=(14, 14, 16, 255))
    # Rillen: viele feine Ringe in leicht wechselndem Grau
    r_out, r_in = D / 2 * 0.985, D / 2 * 0.36
    c = D / 2
    n = 70
    for i in range(n):
        r = r_out - (r_out - r_in) * i / n
        g = 22 + (i * 7) % 13
        dr.ellipse((c - r, c - r, c + r, c + r), outline=(g, g, g + 2, 255), width=max(1, ss))
    # zwei breitere Trennrillen wie zwischen Songs
    for frac in (0.72, 0.55):
        r = D / 2 * frac
        dr.ellipse((c - r, c - r, c + r, c + r), outline=(6, 6, 7, 255), width=3 * ss)
    # Glanzlicht: zwei gegenüberliegende Lichtkeile
    sheen = Image.new("L", (D, D), 0)
    sd = ImageDraw.Draw(sheen)
    for start in (-60, 120):
        sd.pieslice((0, 0, D - 1, D - 1), start, start + 28, fill=70)
    sheen = sheen.filter(ImageFilter.GaussianBlur(D / 25))
    white = Image.new("RGBA", (D, D), (255, 255, 255, 255))
    disc = Image.composite(Image.alpha_composite(disc, Image.merge("RGBA", (*white.split()[:3], sheen))), disc,
                           Image.new("L", (D, D), 255))
    # Label mit dem Motiv
    lab = int(D * 0.34)
    label = ImageOps.fit(art.convert("RGB"), (lab, lab), Image.LANCZOS).convert("RGBA")
    mask = Image.new("L", (lab, lab), 0)
    ImageDraw.Draw(mask).ellipse((0, 0, lab - 1, lab - 1), fill=255)
    disc.paste(label, (int(c - lab / 2), int(c - lab / 2)), mask)
    ld = ImageDraw.Draw(disc)
    ld.ellipse((c - lab / 2, c - lab / 2, c + lab / 2, c + lab / 2), outline=(240, 238, 230, 255), width=3 * ss)
    hole = D * 0.018
    ld.ellipse((c - hole, c - hole, c + hole, c + hole), fill=(10, 10, 12, 255))
    # runde Maske für die Außenkante
    m = Image.new("L", (D, D), 0)
    ImageDraw.Draw(m).ellipse((0, 0, D - 1, D - 1), fill=255)
    disc.putalpha(m)
    return disc.resize((d, d), Image.LANCZOS)


def compose(art_bytes: bytes) -> bytes:
    """KI-Bild → quadratisches Cover (JPEG) mit Hülle und herausschauender Schallplatte."""
    art = Image.open(io.BytesIO(art_bytes)).convert("RGB")
    art = ImageOps.fit(art, (1024, 1024), Image.LANCZOS)

    # Hintergrund: das Motiv stark weichgezeichnet und abgedunkelt
    bg = art.resize((SIZE, SIZE), Image.LANCZOS).filter(ImageFilter.GaussianBlur(40))
    bg = Image.blend(bg, Image.new("RGB", (SIZE, SIZE), (8, 8, 10)), 0.55).convert("RGBA")

    sleeve = int(SIZE * 0.66)
    disc_d = int(sleeve * 0.92)
    sx, sy = int(SIZE * 0.05), (SIZE - sleeve) // 2
    # Schallplatte schaut rechts aus der Hülle heraus
    vx = sx + sleeve - int(disc_d * 0.56)
    vy = sy + (sleeve - disc_d) // 2
    disc = _vinyl(disc_d, art)
    shadow = Image.new("RGBA", (SIZE, SIZE), (0, 0, 0, 0))
    sdr = ImageDraw.Draw(shadow)
    sdr.ellipse((vx + 14, vy + 18, vx + disc_d + 14, vy + disc_d + 18), fill=(0, 0, 0, 150))
    sdr.rectangle((sx + 18, sy + 22, sx + sleeve + 18, sy + sleeve + 22), fill=(0, 0, 0, 170))
    shadow = shadow.filter(ImageFilter.GaussianBlur(18))
    canvas = Image.alpha_composite(bg, shadow)
    canvas.alpha_composite(disc, (vx, vy))

    # Hülle mit dem Motiv, feiner heller Rand und leichter Lichtverlauf
    cover = art.resize((sleeve, sleeve), Image.LANCZOS).convert("RGBA")
    light = Image.new("L", (sleeve, sleeve), 0)
    ImageDraw.Draw(light).polygon([(0, 0), (int(sleeve * .55), 0), (0, int(sleeve * .55))], fill=38)
    light = light.filter(ImageFilter.GaussianBlur(sleeve / 10))
    cover = Image.alpha_composite(cover, Image.merge("RGBA", (*Image.new("RGB", (sleeve, sleeve), (255, 255, 255)).split(), light)))
    ImageDraw.Draw(cover).rectangle((0, 0, sleeve - 1, sleeve - 1), outline=(240, 238, 230, 255), width=4)
    canvas.alpha_composite(cover, (sx, sy))

    out = io.BytesIO()
    canvas.convert("RGB").save(out, "JPEG", quality=90, optimize=True)
    return out.getvalue()

