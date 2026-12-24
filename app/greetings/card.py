"""The card itself: a finished picture for each look, and the person's name
written on it in the card's own script.

The pictures (``assets/christmas-*.jpg``, 1120 px wide for a 560 px card) are
drawn with everything but the name, so making somebody's card is one line of
text on a picture: no browser is needed on the server.
"""

from __future__ import annotations

import functools
import html
import io
from pathlib import Path
from typing import Final

from PIL import Image, ImageDraw, ImageFont

ASSETS: Final = Path(__file__).parent / "assets"

#: This year's card. The key names it in the "already sent" records, so one
#: person gets it once however often the page is used.
OCCASION: Final = "christmas-2026"
TITLE: Final = "Merry Christmas"

#: The looks: the picture and the colour of the name on it.
LOOKS: Final = {
    "green": ("christmas-green.jpg", "#f0d797"),
    "cream": ("christmas-cream.jpg", "#1f5a3c"),
}

#: Where the name's line stands on the picture, and how wide it may be.
BASELINE: Final = 513
WIDEST: Final = 880
SIZE: Final = 82

#: The words on the card, for mail apps that don't show pictures and for
#: screen readers.
WORDS: Final = (
    "Thank you for the heart and effort you put into everything you do, and for the love and "
    "kindness you share so freely. A warm word, a helping hand, a smile at the right moment: "
    "these small things mean more than you know.",
    "May this Christmas fill your home with laughter and your heart with peace. May all the love "
    "you give find its way back to you, and may the new year bring you and your family good "
    "health, happiness and many beautiful moments together.",
)
SIGNED: Final = "Your Digital Assistant, Hamdaz"


@functools.lru_cache(maxsize=4)
def _picture(look: str) -> Image.Image:
    with Image.open(ASSETS / LOOKS[look][0]) as picture:
        return picture.convert("RGB")


def draw(look: str, name: str) -> bytes:
    """The card for one person, as a JPEG."""
    picture = _picture(look).copy()
    words = f"Dear {' '.join(name.split())},"
    size = SIZE
    while True:
        font = ImageFont.truetype(str(ASSETS / "GreatVibes-Regular.ttf"), size)
        if font.getlength(words) <= WIDEST or size <= 40:
            break
        size -= 4
    ImageDraw.Draw(picture).text((picture.width / 2, BASELINE), words, font=font,
                                 fill=LOOKS[look][1], anchor="ms")
    out = io.BytesIO()
    picture.save(out, "JPEG", quality=88, optimize=True, progressive=True, subsampling=0)
    return out.getvalue()


def mail_html(name: str) -> str:
    """The mail: the card, as wide as the screen lets it be (560 at most)."""
    alt = html.escape(" ".join([f"{TITLE} and a Happy New Year.", f"Dear {name},", *WORDS, SIGNED]),
                      quote=True)
    return (
        '<html><body style="margin:0;padding:0"><table role="presentation" width="100%" '
        'cellpadding="0" cellspacing="0"><tr><td align="center" style="padding:20px 8px">'
        f'<img src="cid:card" width="560" alt="{alt}" style="display:block;width:100%;'
        'max-width:560px;height:auto;border:0;border-radius:8px"></td></tr></table></body></html>'
    )
