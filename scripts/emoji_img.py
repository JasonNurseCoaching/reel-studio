"""Colour emoji for text images on every system.

Windows fonts scale freely. Apple's and Google's colour fonts only exist in fixed pixel sizes, so the
emoji is drawn in the size the font has and then scaled.
"""
from PIL import Image, ImageDraw, ImageFont

FONTS = ("C:/Windows/Fonts/seguiemj.ttf", "/System/Library/Fonts/Apple Color Emoji.ttc",
         "/usr/share/fonts/truetype/noto/NotoColorEmoji.ttf")
FIXED = (160, 109, 96)


class Emoji:
    def __init__(self, font, native, size):
        self.font, self.k = font, size / native

    def width(self, text):
        return self.font.getlength(text) * self.k

    def draw(self, image, xy, text):
        """Paste text with its top left corner at xy."""
        box = self.font.getbbox(text)
        tile = Image.new("RGBA", (max(1, int(box[2]) + 2), max(1, int(box[3]) + 2)), (0, 0, 0, 0))
        ImageDraw.Draw(tile).text((0, 0), text, font=self.font, embedded_color=True)
        if self.k != 1:
            tile = tile.resize((max(1, round(tile.width * self.k)), max(1, round(tile.height * self.k))), Image.LANCZOS)
        image.paste(tile, (round(xy[0]), round(xy[1])), tile)


def load(size):
    """Emoji font for this text size, None when the system has none."""
    for path in FONTS:
        for native in (size, *FIXED):
            try:
                return Emoji(ImageFont.truetype(path, native), native, size)
            except OSError:
                continue
    return None
