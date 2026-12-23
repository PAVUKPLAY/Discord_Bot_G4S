import asyncio
import io
import logging
import math
from pathlib import Path
from functools import lru_cache

import discord
from PIL import Image, ImageChops, ImageDraw, ImageFont, GifImagePlugin


LABELS = {
    "events": "ОРГАНИЗАЦИЯ СМЕЖЕК",
    "casino": "КАЗИНО",
    "activity": "АКТИВНОСТЬ ОТРЯДА",
    "monitor": "МОНИТОРИНГ ARMA",
    "welcome": "ДОБРО ПОЖАЛОВАТЬ",
    "application": "ЗАЯВКА В ОТРЯД",
}
ROUTE = [(190, 125), (221, 116), (232, 94), (250, 91), (259, 84),
         (275, 84), (282, 72), (301, 72), (301, 45)]


def animate(draw, name, t):
    a = math.tau * t
    if name == "events":
        step = min(7.999, t * 10)
        i = int(step)
        x, y = (round(p + (q - p) * (step - i)) for p, q in zip(ROUTE[i], ROUTE[i + 1]))
        radius = 5 + int(13 * ((t * 4) % 1))
        draw.ellipse((x-radius, y-radius, x+radius, y+radius), outline=240)
        draw.ellipse((x-3, y-3, x+3, y+3), fill=242, outline=240)
    elif name == "casino":
        x = round(255 + 80 * math.cos(a * 2))
        y = round(83 + 43 * math.sin(a * 2))
        if not (y > 91 and x < 272 or y > 100 and x > 300 or y < 72 and abs(x-258) < 10):
            draw.ellipse((x-5, y-4, x+5, y+6), fill=243)
            draw.ellipse((x-4, y-4, x+4, y+4), fill=241, outline=242)
            draw.ellipse((x-2, y-3, x, y-1), fill=242)
    elif name == "activity":
        for i, (x, y) in enumerate([(195, 59), (258, 81), (299, 125), (260, 20), (321, 59)]):
            r = round(15 * max(0, math.cos(a - i * math.tau / 5)) ** 9)
            if r:
                draw.polygon([(x-r,y), (x-2,y-2), (x,y-r), (x+2,y-2),
                              (x+r,y), (x+2,y+2), (x,y+r), (x-2,y+2)], fill=242)
                draw.ellipse((x-2,y-2,x+2,y+2), fill=241)
    else:
        for j in range(36, -1, -1):
            angle = a - j * .013
            draw.line((256, 91, 256 + 68 * math.cos(angle), 91 + 68 * math.sin(angle)),
                      fill=242 if j == 0 else 245 + j // 4)
        for x, y in [(219, 63), (233, 51), (227, 122), (293, 116)]:
            age = (t - math.atan2(y-91, x-256) / math.tau) % 1
            draw.ellipse((x-2,y-2,x+2,y+2), fill=242 if age < .24 else 240)
            if age < .24:
                r = 3 + int(age * 35)
                draw.ellipse((x-r,y-r,x+r,y+r), outline=242 if age < .09 else 240)


def render(name):
    artwork = {"welcome": "activity", "application": "events"}.get(name, name)
    index = list(LABELS).index(artwork)
    with Image.open(Path(__file__).with_name("panels.jpg")) as sheet:
        base = sheet.crop((0, index * 180, 540, (index + 1) * 180))
    canvas = Image.new("RGB", (540, 220), "#101012")
    canvas.paste(base)
    if name == "monitor":
        # Replace the entire printed scope, including the baked-in sweep.
        grid = ImageDraw.Draw(canvas)
        grid.ellipse((184, 19, 328, 163), fill="#140307", outline="#9e1422", width=2)
        for radius in (17, 34, 51, 68):
            grid.ellipse((256-radius, 91-radius, 256+radius, 91+radius), outline="#97101c")
        for degree in range(0, 360, 5):
            angle = math.radians(degree)
            dx, dy = math.cos(angle), math.sin(angle)
            inner = 0 if degree % 90 == 0 else 62 if degree % 30 == 0 else 66
            grid.line((256+inner*dx, 91+inner*dy, 256+68*dx, 91+68*dy), fill="#b41724")
    font = Path("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf")
    face = ImageFont.truetype(str(font) if font.exists() else "arialbd.ttf", 17)
    ink = ImageDraw.Draw(canvas)
    for x in range(-40, 540, 4):
        ink.line((x,219,x+39,180), fill="#232224")
    for y in (182, 217):
        for x in range(0, 540, 8):
            ink.line((x,y,x+5,y), fill="#cf1525")
    for x in (13, 23, 33, 495, 505, 515):
        ink.polygon([(x,209),(x+7,190),(x+12,190),(x+5,209)], fill="#e81927")
    ink.text((270, 199), "G4S   //   " + LABELS[name], anchor="mm", font=face, fill="#edeae6")
    base = canvas.quantize(240)
    trail = [channel for i in range(10) for channel in (255 - i * 22, 30 - i * 3, 40 - i * 3)]
    base.putpalette(base.getpalette()[:720] + [245,25,40,255,203,94,255,249,230,25,15,12,168,10,22] + trail)
    stream = io.BytesIO()
    header, _ = GifImagePlugin.getheader(base, info={"loop": 0, "optimize": False})
    stream.writelines(header)
    previous = None
    for i in range(120):
        frame = base.copy()
        animate(ImageDraw.Draw(frame), artwork, i / 120)
        bounds = ImageChops.difference(frame, previous).getbbox() if previous else frame.getbbox()
        if not i:
            bounds = (0, 0, 540, 220)
        region = bounds or (0, 0, 1, 1)
        stream.writelines(GifImagePlugin.getdata(frame.crop(region), offset=region[:2], duration=30, disposal=1))
        previous = frame
    stream.write(b";")
    stream.seek(0)
    return stream


@lru_cache(maxsize=2)
def onboarding_art(name):
    return render(name).getvalue()


async def publish(channel, name, embed, view=None, message=None, *, content=None, allowed_mentions=None):
    version = 2 if name == "monitor" else 1
    filename = f"g4s-{name}-v{version}.gif"
    embed.colour = 0xDC1425
    payload = {"embed": embed}
    if content is not None:
        payload["content"] = content
    if allowed_mentions is not None:
        payload["allowed_mentions"] = allowed_mentions
    if view is not None:
        payload["view"] = view
    if message:
        existing = next((a for a in message.attachments if a.filename == filename), None)
        if existing or (message.embeds and filename in (message.embeds[0].image.url or "")):
            embed.set_image(url="attachment://" + filename)
            if name != "monitor" and message.embeds and message.embeds[0].title == embed.title:
                return message
            try:
                return await message.edit(**payload)
            except discord.NotFound:
                message = None
    try:
        if name in {"welcome", "application"}:
            data = io.BytesIO(await asyncio.to_thread(onboarding_art, name))
        else:
            data = await asyncio.to_thread(render, name)
        embed.set_image(url="attachment://" + filename)
        if message:
            try:
                return await message.edit(**payload, attachments=[discord.File(data, filename)])
            except discord.NotFound:
                message = None
                data.seek(0)
        return await channel.send(**payload, file=discord.File(data, filename))
    except (discord.Forbidden, OSError):
        logging.exception("Не удалось прикрепить баннер %s", name)
        embed.remove_image()
        if message:
            return await message.edit(**payload)
        return await channel.send(**payload)
