"""Render a looping title strip once per track, independently of Discord edits."""
import io
import math
from pathlib import Path

from PIL import GifImagePlugin, Image, ImageChops, ImageDraw, ImageFont


def render_banner(title, moving):
    font_path = Path("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf")
    font = ImageFont.truetype(str(font_path) if font_path.exists() else "arialbd.ttf", 17)
    with Image.open(Path(__file__).with_name("player.jpg")) as cover:
        base = Image.new("RGB", (480, 202), "#101012")
        base.paste(cover.resize((480, 160), Image.Resampling.LANCZOS))
    palette = base.quantize(240)
    colors = palette.getpalette()[:720]
    # Reserve consistent thread colours across all GIF frames.
    colors.extend([232, 24, 39, 169, 166, 162, 245, 242, 237, 16, 16, 18])
    colors.extend([35, 34, 36, 90, 8, 15, 82, 80, 78])
    palette.putpalette(colors)
    cloth = ImageDraw.Draw(palette)
    cloth.rectangle((0, 160, 479, 201), fill=243)
    for x in range(-42, 480, 4):
        cloth.line((x, 201, x + 41, 160), fill=244)
    for y in (163, 198):
        cloth.line((0, y, 479, y), fill=245)
        for x in range(0, 480, 8):
            cloth.line((x, y, x + 5, y), fill=240)
    title = " ".join(title.split())[:140]
    phrase = title + "     //     G4S     //     "
    length = max(1, round(font.getlength(phrase)))
    cloth.line((52, 170, 52, 191), fill=241)
    for x in (446, 455, 464):
        cloth.polygon([(x, 191), (x + 7, 171), (x + 12, 171), (x + 5, 191)], fill=240)

    # Render once, then slide a 385-pixel window by exactly one pixel per frame.
    mask = Image.new("1", (length + 385, 26))
    lettering = ImageDraw.Draw(mask)
    for x in range(0, mask.width, length):
        lettering.text((x, 12), phrase if moving else title, font=font, fill=1, anchor="lm")
        if not moving:
            break
    strip = palette.crop((14, 168, 445, 194))
    count = min(length, 660) if moving else 1
    cycles = max(1, round(count / 80))
    # Rotate only the record label, keeping the tonearm and reflections fixed.
    label = base.crop((194, 32, 284, 122))
    circle = Image.new("1", label.size)
    ImageDraw.Draw(circle).ellipse((3, 3, 86, 86), fill=1)
    turns = max(1, round(count / 120))
    output = io.BytesIO()
    header, _ = GifImagePlugin.getheader(palette, info={"loop": 0, "optimize": False})
    output.writelines(header)
    previous = None
    for index in range(count):
        frame = strip.copy()
        position = round(index * length / count)
        window = mask.crop((position, 0, position + 385, 26))
        frame.paste(246, (46, 1, 431, 27), window)
        frame.paste(242, (46, 0, 431, 26), window)
        draw = ImageDraw.Draw(frame)
        for bar in range(7):
            phase = index * math.tau * cycles / count + bar * .8
            height = 3 + round(8 * abs(math.sin(phase)))
            x = bar * 5
            draw.rectangle((x, 13 - height, x + 2, 13 + height), fill=240)
        if moving:
            angle = -360 * index * turns / count
            rotated = label.rotate(angle, resample=Image.Resampling.BILINEAR)
            disc = rotated.quantize(palette=palette, dither=Image.Dither.NONE)
            palette.paste(disc, (194, 32), circle)
        palette.paste(frame, (14, 168))
        region = (14, 32, 445, 194) if index else (0, 0, 480, 202)
        current = palette.crop(region)
        delta = current.copy()
        if previous is not None:
            unchanged = ImageChops.difference(current, previous).point([255] + [0] * 255, "1")
            delta.paste(255, mask=unchanged)
        previous = palette.crop((14, 32, 445, 194)) if not index else current
        output.writelines(GifImagePlugin.getdata(delta, offset=region[:2],
                                                 duration=30, disposal=1, transparency=255))
    output.write(b";")
    output.seek(0)
    return output
