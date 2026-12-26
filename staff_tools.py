"""Moderator log and staff diagnostics."""
import asyncio
import hashlib
import logging
from pathlib import Path
from datetime import datetime, timezone

import aiohttp
import discord

from config import LOG_CHANNEL_ID
from utils import has_moderator_role

log = logging.getLogger(__name__)


async def audit(interaction, action):
    line = f"Сервер {interaction.guild_id} • модератор {interaction.user.id} • канал {interaction.channel_id} • {action}"
    log.info("G4S Audit | %s", line)
    if not LOG_CHANNEL_ID or not interaction.guild:
        return
    channel = interaction.guild.get_channel(LOG_CHANNEL_ID)
    if not channel:
        try:
            channel = await interaction.guild.fetch_channel(LOG_CHANNEL_ID)
        except discord.HTTPException:
            log.exception("Нет доступа к каналу журнала")
            return
    if channel:
        try:
            await channel.send(line[:1900], allowed_mentions=discord.AllowedMentions.none())
        except discord.HTTPException:
            log.exception("Не удалось отправить запись журнала модерации")


class LastError(logging.Handler):
    def __init__(self):
        super().__init__(logging.ERROR)
        self.last = "Ошибок с запуска пока нет"

    def emit(self, record):
        # Keep exception types only. URLs and tokens can appear in exception text.
        kind = record.exc_info[0].__name__ if record.exc_info and record.exc_info[0] else record.levelname
        stamp = datetime.fromtimestamp(record.created, timezone.utc).strftime("%H:%M UTC")
        self.last = f"{stamp} • {record.name}:{record.lineno} • {kind}"


last_error = LastError()


def build_id():
    digest = hashlib.sha256()
    for path in sorted(Path(__file__).parent.glob("*.py")):
        digest.update(path.read_bytes())
    return digest.hexdigest()[:10]


async def probe(session, name, url):
    try:
        async with session.head(url, allow_redirects=False) as response:
            return f"{name} · HTTP {response.status}"
    except (aiohttp.ClientError, asyncio.TimeoutError):
        return f"{name} · нет ответа"


async def show_status(interaction, radio):
    if not has_moderator_role(interaction.user):
        return await interaction.response.send_message("Нет прав.", ephemeral=True)
    await interaction.response.defer(ephemeral=True, thinking=True)
    sources = {"YouTube": "https://www.youtube.com/", "SoundCloud": "https://soundcloud.com/",
               "Radio Browser": "https://de1.api.radio-browser.info/json/stats"}
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=5)) as session:
        results = await asyncio.gather(*(probe(session, name, url) for name, url in sources.items()))
    vc = radio.voice_clients.get(interaction.guild_id) if radio else None
    voice = "Отключён"
    if vc and vc.is_connected():
        state = vc._connection
        ready = "готов" if getattr(state, "can_encrypt", False) else "ожидание"
        voice = f"{vc.channel.mention} • DAVE {getattr(state, 'dave_protocol_version', '—')} • {ready}"
        if vc.source:
            voice += f" • кадров {getattr(vc.source, 'frames', 0)}"
    embed = discord.Embed(title="Состояние G4S", color=0xDC1425)
    embed.add_field(name="Сборка", value=f"{await asyncio.to_thread(build_id)} • discord.py {discord.__version__}", inline=False)
    embed.add_field(name="Голос", value=voice, inline=False)
    embed.add_field(name="Ответ сайтов источников", value="\n".join(results), inline=False)
    embed.add_field(name="Последняя ошибка", value=last_error.last, inline=False)
    if radio and interaction.guild_id in radio.music.last_error:
        embed.add_field(name="Последняя ошибка поиска трека", value=radio.music.last_error[interaction.guild_id], inline=False)
    if radio:
        embed.add_field(name="Очередь", value=str(len(radio.music.queues.get(interaction.guild_id, ()))), inline=True)
    embed.set_footer(text="HTTP проверяет доступ к сайту. Воспроизведение зависит от конкретного трека.")
    await interaction.followup.send(embed=embed, ephemeral=True)
