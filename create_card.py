import random
from math import sin
from pathlib import Path
from PIL import Image, ImageDraw, ImageEnhance, ImageFilter, ImageFont, ImageOps

BASE_DIR = Path(__file__).resolve().parent
FONT_DIR = BASE_DIR / "fonts"
CARD_SIZE = (768, 1024)

TITLE_FONT = FONT_DIR / "SuperBread-ywdRV.ttf"
BODY_FONT = FONT_DIR / "Caprasimo-Regular.ttf"

RAINBOW = (
    "#ff0000", "#ff7f46", "#c8c846", "#64e646",
    "#0000ff", "#4b0082", "#9400d3",
)

def add_glitter(image):
    width, height = image.size
    layer = Image.new("RGBA", image.size)
    draw = ImageDraw.Draw(layer)
    colors = (
        (255, 255, 255, 195),
        (255, 215, 0, 165),
        (173, 216, 230, 150),
        (255, 182, 193, 150),
    )

    for _ in range(6000):
        x = random.randrange(width)
        y = random.randrange(height)
        size = random.choice((2, 3, 5, 6))
        draw.ellipse((x, y, x + size, y + size), fill=random.choice(colors))

    return Image.alpha_composite(image, layer.filter(ImageFilter.GaussianBlur(0.3)))


def apply_hologram(image):
    width, height = image.size
    strip = Image.new("RGBA", (width, 1))
    strip.putdata([
        (
            int(128 + 127 * sin(x / 20)),
            int(128 + 127 * sin(x / 25 + 2)),
            int(128 + 127 * sin(x / 30 + 4)),
            40,
        )
        for x in range(width)
    ])
    rainbow = strip.resize((width, height), Image.Resampling.NEAREST)

    noise = Image.effect_noise(image.size, 64)
    noise = ImageEnhance.Contrast(noise).enhance(2.0).convert("RGBA")
    noise.putalpha(40)

    result = Image.alpha_composite(image, rainbow)
    result = Image.alpha_composite(result, noise)
    result = result.filter(ImageFilter.SMOOTH_MORE)
    result = ImageEnhance.Brightness(result).enhance(1.05)
    result = ImageEnhance.Contrast(result).enhance(1.1)
    if random.randrange(10) == 0:
        result = add_glitter(result)

    return result


def draw_rainbow_line(image, text, font_path, size, y, *, align="center", left=None, digit_cell=None, color_offset=0):
    layer = Image.new("RGBA", image.size)
    draw = ImageDraw.Draw(layer)

    for font_size in range(size, 17, -1):
        font = ImageFont.truetype(str(font_path), font_size)
        widths = [draw.textlength(char, font=font) for char in text]
        line_width = sum(widths)
        if line_width <= image.width - 64:
            break
    else:
        raise ValueError(f"Letters overflow: {text}")

    if digit_cell is not None:
        line_width = len(text) * digit_cell

    if left is not None:
        x = left
    elif align == "right":
        x = image.width - 32 - line_width
    else:
        x = (image.width - line_width) / 2

    for index, (char, advance) in enumerate(zip(text, widths)):
        cell_width = digit_cell if digit_cell is not None else advance
        char_x = x + (cell_width - advance) / 2

        draw.text((char_x + 4, y + 5), char, font=font, fill=(0, 0, 0, 200))
        draw.text(
            (char_x, y),
            char,
            font=font,
            fill=RAINBOW[(color_offset + index) % len(RAINBOW)],
            stroke_width=3,
            stroke_fill="white",
        )
        x += cell_width
    glow = layer.filter(ImageFilter.GaussianBlur(5))
    return Image.alpha_composite(Image.alpha_composite(image, glow), layer)


def create_card(artwork_path, name, atk, defense, hp, flavor_text=""):
    with Image.open(artwork_path) as source:
        artwork = ImageOps.exif_transpose(source).convert("RGBA")
        card = ImageOps.fit(artwork, CARD_SIZE, Image.Resampling.LANCZOS)

    card = apply_hologram(card)
    card = draw_rainbow_line(card, name.upper(), TITLE_FONT, size=50, y=12)

    flavor_text = flavor_text.strip()
    stats_top = 802 if flavor_text else 846
    stats = (("ATK:", atk), ("DEF:", defense), ("HP:", hp))

    label_x = card.width - 250
    digit_width = 28

    color_offset = 0
    for row, (label, value) in enumerate(stats):
        y = stats_top + row * 46
        value_text = str(value)

        card = draw_rainbow_line(
            card, label, BODY_FONT, size=36, y=y,
            left=label_x,
            color_offset=color_offset,
        )
        color_offset += len(label)

        card = draw_rainbow_line(
            card, value_text, BODY_FONT, size=36, y=y,
            align="right", digit_cell=digit_width,
            color_offset=color_offset,
        )
        color_offset += len(value_text)
    if flavor_text:
        layer = Image.new("RGBA", card.size)
        draw = ImageDraw.Draw(layer)
        font = ImageFont.truetype(str(BODY_FONT), 20)
        position = (card.width / 2, 978)

        if "\n" in flavor_text:
            raise ValueError("Need to be shorter")

        left, _, right, _ = draw.textbbox(
            position,
            flavor_text,
            font=font,
            anchor="mm",
            stroke_width=1,
        )

        if right - left > card.width - 64:
            raise ValueError("Need to be shorter")

        draw.text(
            position,
            flavor_text,
            font=font,
            anchor="mm",
            fill="white",
            stroke_width=1,
            stroke_fill="black",
        )

        card = Image.alpha_composite(card, layer)

    return card
