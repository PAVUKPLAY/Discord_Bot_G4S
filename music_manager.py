import asyncio
from dataclasses import dataclass
from utils import has_moderator_role
import json
import logging
import re
import sys
import time
from collections import defaultdict, deque
from html.parser import HTMLParser
from urllib.parse import parse_qs, urlsplit

import aiohttp
import discord
from discord import ui

log = logging.getLogger(__name__)
youtube_retry_at = 0.0


class Metadata(HTMLParser):
    def __init__(self):
        super().__init__()
        self.tags = {}

    def handle_starttag(self, tag, attrs):
        if tag == "meta":
            fields = dict(attrs)
            self.tags[fields.get("property") or fields.get("name")] = fields.get("content") or ""


def identify(query):
    if "://" not in query and not query.startswith("www."):
        return "Поиск", query
    url = urlsplit(query if "://" in query else "https://" + query)
    host = (url.hostname or "").removeprefix("www.")
    path = url.path.rstrip("/")
    if host in {"soundcloud.com", "m.soundcloud.com"} and re.fullmatch(r"/[\w-]+/[\w-]+", path):
        return "SoundCloud", "https://soundcloud.com" + path
    if host in {"youtube.com", "music.youtube.com", "m.youtube.com", "youtu.be"}:
        video = parse_qs(url.query).get("v", [""])[0]
        if host == "youtu.be" or path.startswith(("/shorts/", "/embed/")):
            video = path.split("/")[-1]
        if re.fullmatch(r"[\w-]{11}", video):
            return "YouTube", "https://www.youtube.com/watch?v=" + video
    if host == "open.spotify.com" and re.fullmatch(r"(/intl-[\w-]+)?/track/[a-zA-Z0-9]{22}", path):
        return "Spotify", "https://open.spotify.com/track/" + path.split("/")[-1]
    if host in {"music.yandex.ru", "music.yandex.com", "music.yandex.kz", "music.yandex.by"}:
        if re.fullmatch(r"(/album/\d+)?/track/\d+", path):
            return "Яндекс Музыка", f"https://{host}{path}"
    if host in {"vk.com", "m.vk.com", "vk.ru", "music.vk.com", "music.vk.ru"}:
        if re.fullmatch(r"/(audio-?\d+_\d+|music/(album/)?track/[\w-]+|track/[\w-]+)", path):
            return "VK Музыка", f"https://{host}{path}"
        if re.fullmatch(r"/(video|clip)-?\d+_\d+", path):
            return "VK Видео", "https://vk.com" + path
    raise ValueError("Нужна ссылка на один трек или видео. Можно ввести исполнителя и название.")


async def public_title(url):
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=10)) as session:
        async with session.get(url, allow_redirects=False) as response:
            if response.status != 200:
                raise ValueError("Страница недоступна. Введи исполнителя и название.")
            parser = Metadata()
            body = bytearray()
            async for chunk in response.content.iter_chunked(16384):
                body.extend(chunk)
                if b"</head>" in body or len(body) >= 1024 * 1024:
                    break
            parser.feed(body.decode(response.charset or "utf-8", errors="replace"))
    title = parser.tags.get("og:title", "").strip()
    if not title or title.lower() in {"spotify", "яндекс музыка", "вконтакте", "vk музыка", "vk"}:
        raise ValueError("Сервис скрыл название. Введи исполнителя и название.")
    if "open.spotify.com" in url:
        artist = parser.tags.get("og:description", "").split(" · ")[0]
        if artist and len(artist) < 90:
            title = f"{artist} {title}"
    return title[:180]


async def youtube_title(url):
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=8)) as session:
        async with session.get("https://www.youtube.com/oembed", params={"url": url, "format": "json"}) as response:
            response.raise_for_status()
            return (await response.json()).get("title", "").strip()[:180]


async def resolve(query):
    service, target = identify(query)
    if service in {"VK Видео", "SoundCloud"}:
        return await extract(service, target)
    direct = service == "YouTube"
    if not direct and service != "Поиск":
        target = await public_title(target)
    if time.monotonic() >= youtube_retry_at:
        try:
            if direct:
                return await extract(service, target)
            return await extract(service + " → YouTube", "ytsearch1:" + target)
        except (ValueError, asyncio.TimeoutError):
            log.info("Поиск альтернативной записи на SoundCloud")
    if direct:
        try:
            target = await youtube_title(target)
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError):
            target = ""
        if not target:
            raise ValueError("YouTube недоступен. Введи название и исполнителя для поиска на SoundCloud.")
    return await extract(service + " → SoundCloud", "scsearch5:" + target)


async def extract(service, target):
    global youtube_retry_at
    options = ["--ignore-errors", "--max-downloads", "1"] if target.startswith("scsearch5:") else []
    formats = "bestaudio[protocol=https]/best[protocol=https]"
    if service.endswith("SoundCloud"):
        formats += "/bestaudio[protocol^=m3u8]"
    process = await asyncio.create_subprocess_exec(
        sys.executable, "-X", "utf8", "-m", "yt_dlp", "--ignore-config", "--no-playlist",
        "--no-warnings", "--socket-timeout", "10", "--retries", "1",
        "--match-filter", "!is_live", "-f", formats, *options,
        "--simulate", "--print", "%(.{title,url,duration,thumbnail})j", "--", target,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
    )
    try:
        output, errors = await asyncio.wait_for(process.communicate(), 50)
    finally:
        if process.returncode is None:
            process.kill()
            await process.wait()
    # A skipped search result can set a nonzero exit code even when a later match succeeds.
    if not output.strip():
        lines = errors.decode("utf-8", "replace").splitlines()
        if service.endswith("YouTube") and b"Sign in to confirm" in errors:
            youtube_retry_at = time.monotonic() + 600
            log.warning("YouTube запросил вход. На 10 минут переключаю поиск на SoundCloud.")
        reason = next((line for line in lines if "ERROR:" in line), "Нет подходящего аудиопотока")
        log.warning("yt-dlp (%s), код %s: %s", service, process.returncode,
                    re.sub(r"https?://\S+", "[URL]", reason)[:350])
        raise ValueError("Запись недоступна. Попробуй другое название или ссылку.")
    result = json.loads(output.decode("utf-8").splitlines()[0])
    if not result["url"].startswith("https://"):
        raise ValueError("Не удалось получить аудиопоток.")
    return f"{result['title'][:140]} · {service}", result["url"], result.get("duration"), result.get("thumbnail")


@dataclass(frozen=True, eq=False)
class Request:
    query: str
    owner: int | None


class QueueRemoval(ui.Select):
    def __init__(self, guild, music, user, start=0):
        self.guild_id = guild
        self.music = music
        self.owner = user.id
        self.snapshot = list(music.queues[guild])
        options = [discord.SelectOption(label=f"{i}. {item.query}"[:100], value=str(i))
                   for i, item in enumerate(self.snapshot, 1)
                   if item.owner == user.id or has_moderator_role(user)][start:start+25]
        super().__init__(placeholder="Снять заказ по номеру" if not start else "Остальные заказы", options=options)

    async def callback(self, interaction):
        if interaction.user.id != self.owner or interaction.guild_id != self.guild_id:
            return await interaction.response.send_message("Откройте свою очередь.", ephemeral=True)
        request = self.snapshot[int(self.values[0]) - 1]
        if request.owner != interaction.user.id and not has_moderator_role(interaction.user):
            return await interaction.response.send_message("Нет прав.", ephemeral=True)
        queue = self.music.queues.get(self.guild_id)
        if queue and request in queue:
            queue.remove(request)
            result = "Заказ снят."
        else:
            result = "Запись уже запущена или снята."
        await interaction.response.edit_message(content=result, view=None)
        await self.music.radio.update_control_panel(self.guild_id)


class MusicManager:
    def __init__(self, radio):
        self.radio = radio
        self.queues = defaultdict(deque)
        self.tasks = {}
        self.current = {}
        self.finished = {}
        self.active_query = {}
        self.last_error = {}

    def cancel(self, guild):
        task = self.tasks.pop(guild, None)
        if task:
            task.cancel()
        self.queues.pop(guild, None)
        self.current.pop(guild, None)
        self.finished.pop(guild, None)
        self.active_query.pop(guild, None)

    def add(self, guild, query, owner=None):
        identify(query)
        if len(self.queues[guild]) >= 30:
            raise ValueError("В очереди уже 30 треков.")
        self.queues[guild].append(Request(query, owner))
        if guild not in self.tasks:
            retry = self.radio.retry_tasks.pop(guild, None)
            if retry:
                retry.cancel()
            self.tasks[guild] = asyncio.create_task(self.run(guild))

    async def run(self, guild):
        radio = self.radio
        loop = asyncio.get_running_loop()
        try:
            while self.queues[guild]:
                request = self.queues[guild].popleft()
                query = request.query
                self.active_query[guild] = request
                self.current[guild] = "Ищу запись…"
                await radio.update_control_panel(guild)
                try:
                    title, url, duration, thumbnail = await resolve(query)
                    vc = radio.voice_clients.get(guild)
                    if not vc or not vc.is_connected():
                        break
                    source = radio._create_source(url, guild)
                    source.duration = duration
                    source.thumbnail = thumbnail
                    radio.playback_ids.pop(guild, None)
                    vc.stop()
                    done = loop.create_future()
                    self.finished[guild] = done
                    def complete(error, future=done):
                        if not future.done():
                            future.set_result(error)
                    try:
                        vc.play(source, after=lambda error, callback=complete: loop.call_soon_threadsafe(callback, error))
                        radio.monitor(guild, vc, source)
                    except Exception:
                        source.cleanup()
                        raise
                    self.current[guild] = title
                    await radio.update_control_panel(guild)
                    error = await done
                    if error:
                        raise error
                except ValueError as error:
                    self.last_error[guild] = str(error)[:160]
                    log.warning("Трек пропущен: %s", error)
                    await radio._notify("⚠️ " + str(error))
                except Exception as error:
                    self.last_error[guild] = type(error).__name__
                    log.warning("Трек пропущен: %s", type(error).__name__, exc_info=True)
                    await radio._notify("⚠️ Трек недоступен. Попробуйте указать исполнителя и название.")
                finally:
                    if self.tasks.get(guild) is asyncio.current_task():
                        self.finished.pop(guild, None)
        finally:
            if self.tasks.get(guild) is asyncio.current_task():
                self.tasks.pop(guild)
                self.active_query.pop(guild, None)
                self.current.pop(guild, None)
                vc = radio.voice_clients.get(guild)
                if guild in radio.playback_ids and vc and vc.is_playing():
                    await radio.update_control_panel(guild)
                else:
                    await self.restore(guild)

    async def restore(self, guild):
        radio = self.radio
        vc = radio.voice_clients.get(guild)
        if vc and not vc.is_connected():
            await radio._reconnect_voice(guild)
        if guild in self.tasks or guild not in radio.voice_clients:
            return
        if guild in radio.current_urls:
            url, name = radio.current_urls[guild], radio.current_stations[guild]
            if not await radio.play_url(guild, url, name):
                await radio._retry_stream(guild, name, url)
        else:
            await radio.auto_start(radio.bot)
        await radio.update_control_panel(guild)


class AddTrack(ui.Modal, title="Добавить музыку"):
    query = ui.TextInput(label="Название или ссылка на один трек",
                         placeholder="YouTube, Spotify, Яндекс Музыка, VK, SoundCloud", max_length=400)

    def __init__(self, view):
        super().__init__(timeout=300)
        self.panel = view

    async def on_submit(self, interaction):
        if not await self.panel.in_voice(interaction):
            return
        query = self.query.value.strip()
        if not query:
            return await interaction.response.send_message("Введи название.", ephemeral=True)
        try:
            self.panel.radio_manager.music.add(interaction.guild_id, query, interaction.user.id)
        except ValueError as error:
            return await interaction.response.send_message(str(error), ephemeral=True)
        await interaction.response.send_message("Добавлено в очередь.", ephemeral=True)
        await self.panel.radio_manager.update_control_panel(interaction.guild_id)


class MusicControls(ui.View):
    @ui.button(label="Добавить трек", emoji="➕", style=discord.ButtonStyle.danger,
               custom_id="music_add", row=0)
    async def add_track(self, interaction, button):
        if await self.in_voice(interaction):
            await interaction.response.send_modal(AddTrack(self))

    @ui.button(label="Очередь", emoji="📋", custom_id="music_queue", row=0)
    async def queue(self, interaction, button):
        music = self.radio_manager.music
        guild = interaction.guild_id
        current = music.current.get(guild, "Радио")
        active = music.active_query.get(guild)
        if active and active.owner:
            current += f" · <@{active.owner}>"
        lines = [current[:180]]
        for i, item in enumerate(music.queues[guild], 1):
            label = "Трек по ссылке" if "://" in item.query else discord.utils.escape_markdown(item.query)[:26]
            author = f"<@{item.owner}>" if item.owner else "—"
            lines.append(f"{i}. {label} · {author}")
        view = ui.View(timeout=120)
        if music.queues[guild]:
            removal = QueueRemoval(guild, music, interaction.user)
            if removal.options:
                view.add_item(removal)
                if len(removal.options) == 25 and len(music.queues[guild]) > 25:
                    tail = QueueRemoval(guild, music, interaction.user, start=25)
                    if tail.options:
                        view.add_item(tail)
        await interaction.response.send_message("\n".join(lines)[:1999], ephemeral=True, view=view if view.children else None,
                                                allowed_mentions=discord.AllowedMentions.none())

    @ui.button(label="Пауза / Пуск", emoji="⏯️", custom_id="music_pause", row=1)
    async def pause(self, interaction, button):
        if await self.in_voice(interaction):
            await self.radio_manager.request_action(interaction, "toggle")

    @ui.button(label="Далее", emoji="⏭️", custom_id="music_skip", row=1)
    async def skip(self, interaction, button):
        if await self.in_voice(interaction):
            await self.radio_manager.request_action(interaction, "skip")
