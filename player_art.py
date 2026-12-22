"""Render a looping title strip once per track, independently of Discord edits."""
import io
import math
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont


def render_banner(title, moving):
    font_path = Path("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf")
    font = ImageFont.truetype(str(font_path) if font_path.exists() else "arialbd.ttf", 17)
    with Image.open(Path(__file__).with_name("player.jpg")) as cover:
        base = Image.new("RGB", (480, 202), "#0d0820")
        base.paste(cover.resize((480, 160), Image.Resampling.LANCZOS))
    palette = base.quantize(240)
    colors = palette.getpalette()[:720]
    colors.extend([95, 235, 243, 181, 139, 255, 242, 240, 255, 13, 8, 32])
    palette.putpalette(colors)
    title = " ".join(title.split())[:140]
    phrase = title + "     •     G4S     •     "
    length = max(1, round(font.getlength(phrase)))
    count = min(180, max(48, length // 4)) if moving else 1
    frames = []
    for index in range(count):
        frame = palette.copy()
        draw = ImageDraw.Draw(frame)
        draw.rectangle((0, 160, 479, 201), fill=243)
        offset = round(index * length / count)
        for x in range(60 - offset, 480, length):
            draw.text((x, 180), phrase if moving else title, font=font, fill=242, anchor="lm")
            if not moving:
                break
        draw.rectangle((0, 160, 59, 201), fill=243)
        for bar in range(7):
            height = 3 + round(8 * abs(math.sin(index * math.tau * 3 / count + bar * .8)))
            x = 14 + bar * 5
            draw.rectangle((x, 181 - height, x + 2, 181 + height), fill=240 if bar < 4 else 241)
        frames.append(frame)
    output = io.BytesIO()
    frames[0].save(output, "GIF", save_all=True, append_images=frames[1:], loop=0,
                   duration=max(80, round(length * 20 / count)), optimize=False, disposal=1)
    output.seek(0)
    return output
