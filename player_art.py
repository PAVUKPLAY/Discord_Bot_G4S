"""Render a looping title strip once per track, independently of Discord edits."""
import io
import math
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont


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
    count = min(180, max(48, length // 4)) if moving else 1
    frames = []
    for index in range(count):
        frame = palette.copy()
        draw = ImageDraw.Draw(frame)
        offset = round(index * length / count)
        for x in range(60 - offset, 480, length):
            label = phrase if moving else title
            draw.text((x, 181), label, font=font, fill=246, anchor="lm")
            draw.text((x, 180), label, font=font, fill=242, anchor="lm")
            if not moving:
                break
        frame.paste(palette.crop((0, 160, 60, 202)), (0, 160))
        for bar in range(7):
            height = 3 + round(8 * abs(math.sin(index * math.tau * 3 / count + bar * .8)))
            x = 14 + bar * 5
            draw.rectangle((x, 181 - height, x + 2, 181 + height), fill=240)
        draw.line((52, 170, 52, 191), fill=241)
        frame.paste(palette.crop((445, 160, 480, 202)), (445, 160))
        for x in (446, 455, 464):
            draw.polygon([(x, 191), (x + 7, 171), (x + 12, 171), (x + 5, 191)], fill=240)
        frames.append(frame)
    output = io.BytesIO()
    frames[0].save(output, "GIF", save_all=True, append_images=frames[1:], loop=0,
                   duration=max(80, round(length * 20 / count)), optimize=False, disposal=1)
    output.seek(0)
    return output
