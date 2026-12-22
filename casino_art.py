import io
import math
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

GOLD = "#ffcf70"
WHITE = "#f4f1eb"
RED = "#ef2338"
SYMBOLS = {"💎": "◆", "⭐": "★", "🍉": "7", "🍇": "●", "🍋": "♦", "🍒": "♥"}


def font(size):
    path = Path("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf")
    return ImageFont.truetype(str(path) if path.exists() else "arialbd.ttf", size)


def surface(title, height):
    image = Image.new("RGB", (720, height), "#101012")
    draw = ImageDraw.Draw(image)
    for x in range(-height, 720, 7):
        draw.line((x, height, x + height, 0), fill="#1c1c1f")
    draw.rounded_rectangle((3, 3, 716, height - 4), 18, outline="#938f8c", width=3)
    draw.rounded_rectangle((10, 10, 709, height - 11), 12, outline="#ac1726", width=2)
    draw.text((34, 30), "G4S  //  КАЗИНО", font=font(16), fill=GOLD)
    draw.text((32, 58), title, font=font(31), fill=WHITE)
    with Image.open(Path(__file__).with_name("panels.jpg")) as sheet:
        badge = sheet.crop((0, 180, 540, 360)).resize((204, 68), Image.Resampling.LANCZOS)
        image.paste(badge, (482, 24))
    draw.line((32, 108, 688, 108), fill=RED, width=2)
    return image


def card(title, rows):
    image = surface(title, 144 + 57 * len(rows))
    draw = ImageDraw.Draw(image)
    for i, (label, value, accent) in enumerate(rows):
        y = 124 + i * 57
        draw.rounded_rectangle((31, y, 688, y + 49), 8, fill="#212124" if i % 2 == 0 else "#19191c")
        for x, text, anchor, color, limit in (
            (45, label, "lm", WHITE, 385), (674, value, "rm", accent, 225)
        ):
            face = font(19)
            if face.getlength(text) > limit:
                while face.getlength(text + "…") > limit:
                    text = text[:-1]
                text += "…"
            draw.text((x, y + 24), text, font=face, anchor=anchor, fill=color)
    stream = io.BytesIO()
    image.save(stream, "PNG")
    stream.seek(0)
    return stream


def animation(game, result):
    base = surface({"slots": "Слоты", "coin": "Монетка", "roulette": "Рулетка"}[game], 318)
    frames = []
    for i in range(32):
        frame = base.copy()
        draw = ImageDraw.Draw(frame)
        t = i / 31
        if game == "slots":
            icons = list(SYMBOLS.values())
            for j, symbol in enumerate(result):
                x = 132 + j * 158
                draw.rounded_rectangle((x, 137, x + 140, 269), 14, fill="#222225", outline=RED, width=3)
                current = icons[(i + 2 * j) % len(icons)] if i < 21 + 4 * j else SYMBOLS[symbol]
                draw.text((x + 70, 202), current, font=font(62), fill=GOLD, anchor="mm")
        elif game == "coin":
            half = max(6, round(75 * abs(math.cos(t * math.tau * 3))))
            draw.ellipse((360 - half, 128, 360 + half, 278), fill="#9d6022", outline=GOLD, width=4)
            if half > 37:
                side = result if i >= 28 else ("орёл" if math.cos(t * math.tau * 3) > 0 else "решка")
                draw.text((360, 202), side.upper(), font=font(18), fill=WHITE, anchor="mm")
        else:
            spin, red = result
            draw.ellipse((278, 122, 442, 286), fill="#201b1a", outline=GOLD, width=4)
            for slot in range(37):
                draw.pieslice((283, 127, 437, 281), slot * 360 / 37, (slot + 1) * 360 / 37,
                              fill="#16754e" if slot == 0 else "#a82030" if slot in red else "#222225",
                              outline="#cfaa6b")
            draw.ellipse((318, 162, 402, 246), fill="#121215", outline=GOLD, width=2)
            angle = math.tau * (4 * (1 - (1 - t) ** 2) + (spin + .5) / 37)
            x, y = 360 + 62 * math.cos(angle), 204 + 62 * math.sin(angle)
            draw.ellipse((x - 5, y - 5, x + 5, y + 5), fill=WHITE)
            draw.text((360, 204), str(spin) if i == 31 else "•", font=font(32), fill=WHITE, anchor="mm")
        frames.append(frame)
    stream = io.BytesIO()
    frames[0].save(stream, "GIF", save_all=True, append_images=frames[1:],
                   duration=[50] * 31 + [2500])
    stream.seek(0)
    return stream
