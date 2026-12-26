#!/usr/bin/env python3
"""Build the two fonts embedded in lib/card.css, and write them into it.

Neither font draws anything. They only set how wide characters are.
  Boat Bar   U+2800, A, O, P, or U followed by variation selector 17 + N is N/100 em wide, everything else is 0.
             lib/card.py puts such pairs in a label, and the css draws them as bars.
  Boat Hide  the characters that only the phone app should show are 0 wide.

Run: uv run --no-project --with fonttools==4.60.1 --with brotli==1.1.0 python tools/make_fonts.py
"""
import base64
import io
import os
import re
from pathlib import Path

os.environ["SOURCE_DATE_EPOCH"] = "0"  # the same bytes on every run

from fontTools.fontBuilder import FontBuilder  # noqa: E402
from fontTools.pens.ttGlyphPen import TTGlyphPen  # noqa: E402
from fontTools.ttLib.tables._g_l_y_f import Glyph  # noqa: E402

CSS = Path(__file__).resolve().parent.parent / "lib/card.css"


def make(family, codes, bases=()):
    pen = TTGlyphPen(None)  # browsers refuse a font without any outline, so .notdef has a tiny one
    pen.moveTo((0, 0))
    pen.lineTo((0, 10))
    pen.lineTo((10, 0))
    pen.closePath()
    names = [".notdef", "zero"] + [f"p{n}" for n in range(101) if bases]
    font = FontBuilder(1000, isTTF=True)
    font.setupGlyphOrder(names)
    font.setupCharacterMap(
        {code: "zero" for code in codes},
        uvs=[(base, 0xE0100 + n, f"p{n}") for base in bases for n in range(101)] or None,
    )
    font.setupGlyf({name: pen.glyph() if name == ".notdef" else Glyph() for name in names})
    font.setupHorizontalMetrics({name: (int(name[1:]) * 10 if name[0] == "p" else 0, 0) for name in names})
    font.setupHorizontalHeader(ascent=800, descent=-200)
    font.setupNameTable({"familyName": family, "styleName": "Regular"})
    font.setupOS2(sTypoAscender=800, sTypoDescender=-200, usWinAscent=800, usWinDescent=200)
    font.setupPost(keepGlyphNames=False)
    font.font.flavor = "woff2"
    out = io.BytesIO()
    font.font.save(out)
    return base64.b64encode(out.getvalue()).decode()


FONTS = {
    "Boat Bar": make("Boat Bar", [*range(0x20, 0x7F), 0xB7, 0x2005, 0x2800], [0x2800, *map(ord, "AOPU")]),
    "Boat Hide": make("Boat Hide", [0x2003, 0x2009, 0x2500, 0x2503, 0x2542, 0x2800, 0x1F7E1, 0x1F7E2, 0x1F7E6, 0x1F7E7]),
}

css = CSS.read_text(encoding="utf-8")
for family, data in FONTS.items():
    css, count = re.subn(rf'(font-family: "{family}";\s+src: url\(data:font/woff2;base64,)[^)]*', lambda m: m[1] + data, css)
    assert count == 1, family
CSS.write_text(css, encoding="utf-8")
print("Wrote both fonts into lib/card.css")
