import discord
from public_radio import RadioPipe, checked_url
import aiohttp
import asyncio
import logging
import time
import audioop
from collections import defaultdict
from discord import FFmpegPCMAudio, PCMVolumeTransformer, ui
from urllib.parse import urlparse
from config import RADIO_VOICE_CHANNEL_ID, RADIO_TEXT_CHANNEL_ID, RADIO_DEFAULT_STATION, RADIO_DEFAULT_VOLUME
from utils import has_moderator_role
from toggle_manager import get_status
from music_manager import MusicControls, MusicManager
from player_art import render_banner

logger = logging.getLogger(__name__)


class VoiceDrops(logging.Filter):
    """Expose UDP failures without logging every packet or voice payloads."""
    count = 0

    def filter(self, record):
        if record.levelno >= logging.WARNING:
            return True
        if str(record.msg).startswith("A packet has been dropped"):
            self.count += 1
            if self.count == 1 or self.count % 500 == 0:
                logger.warning("Голос G4S: ошибок отправки UDP за время работы: %d", self.count)
        return False


voice_log = logging.getLogger("discord.voice_client")
voice_log.addFilter(VoiceDrops())
voice_log.setLevel(logging.DEBUG)

RADIO_API_BASE = "https://de1.api.radio-browser.info/json"

FFMPEG_OPTIONS = {
    "before_options": "-nostdin -loglevel warning -reconnect 1 -reconnect_streamed 1 -reconnect_delay_max 3 -rw_timeout 10000000",
    "options": "-vn"
}

AUDIO_EXTENSIONS = (".mp3", ".aac", ".ogg", ".m3u8", ".m3u", ".pls", ".opus", ".flac", ".wav", ".mp4", ".webm")
STREAM_KEYWORDS = ("stream", "live", "radio", "listen", "air", "broadcast", "play", "icecast", "shoutcast", "audio")

MAX_RETRIES = 3
RETRY_DELAY = 10

FALLBACK_STATION = "Radio Record"
RECORD_STREAM = "https://radiorecord.hostingradio.ru/rr_main96.aacp"


class CheckedAudio(PCMVolumeTransformer):
    def __init__(self, source, volume):
        super().__init__(source, volume)
        self.last_sound = time.monotonic()
        self.audible = False
        self.frames = 0

    def cleanup(self):
        if getattr(self, "stream", None):
            self.stream.close()
        super().cleanup()

    def read(self):
        pcm = super().read()
        if not pcm:
            error = getattr(self.original, "_current_error", None)
            if error:
                raise error
            if not self.frames:
                raise RuntimeError("FFmpeg не вернул ни одного аудиокадра")
            return b""
        self.frames += 1
        if audioop.max(pcm, 2) > 8:
            self.last_sound = time.monotonic()
            self.audible = True
        return pcm

def _classify_url(url: str):
    try:
        checked_url(url)
        parsed = urlparse(url)
        port = parsed.port
    except ValueError:
        return False
    if not parsed.scheme or not parsed.netloc: return False
    path = (parsed.path or "").lower()
    if any(path.endswith(ext) for ext in AUDIO_EXTENSIONS): return True
    if port in (8000, 8001, 8080, 8443, 9000): return True
    if any(kw in path for kw in STREAM_KEYWORDS): return True
    if path in ("", "/", "/index.html", "/index.htm", "/index.php"): return False
    return None

async def _ensure_user_in_bot_voice(interaction: discord.Interaction, radio_manager: 'RadioManager') -> bool:
    vc = radio_manager.voice_clients.get(interaction.guild_id)
    if not vc or not vc.is_connected():
        await interaction.response.send_message("❌ Бот не подключён к голосовому каналу.", ephemeral=True)
        return False
    user_voice = getattr(interaction.user, "voice", None)
    if not user_voice or not user_voice.channel:
        await interaction.response.send_message(f"❌ Вы должны находиться в голосовом канале {vc.channel.mention}.", ephemeral=True)
        return False
    if user_voice.channel.id != vc.channel.id:
        await interaction.response.send_message(f"❌ Вы должны находиться в голосовом канале {vc.channel.mention}.", ephemeral=True)
        return False
    return True

class RadioManager:
    def __init__(self):
        self.voice_clients = {}
        self.current_stations = {}
        self.current_urls = {}
        self.control_messages = {}
        self.control_views = {}
        self.bot = None
        self.playback_ids = {}
        self.fallback_guilds = set()
        self.retry_count = {}
        self.retry_tasks = {}
        self.volumes = {}
        self.music = MusicManager(self)
        self.monitors = {}
        self.recoveries = {}
        self.dave_attempts = defaultdict(int)
        self.panel_locks = defaultdict(asyncio.Lock)
        self.panel_tasks = {}
        self.panel_dirty = set()
        self.panel_state = {}
        self.banner_keys = {}
        self.ballots = {}

    async def request_action(self, interaction, action):
        guild = interaction.guild_id
        vc = self.voice_clients.get(guild)
        if not vc or not vc.is_connected() or not interaction.user.voice or interaction.user.voice.channel != vc.channel:
            return await interaction.response.send_message("Зайди в канал бота.", ephemeral=True)
        if action == "toggle":
            action = "resume" if vc.is_paused() else "pause"
        vote = RadioChangeVoteView(self, interaction, vc.channel, action)
        if not vote.valid():
            return await interaction.response.send_message("Сейчас нет активного трека.", ephemeral=True)
        previous = self.ballots.get(guild)
        if previous and previous.valid() and not previous.is_finished():
            return await interaction.response.send_message("В канале уже идёт голосование.", ephemeral=True)
        if previous:
            await previous.close_poll()
        if vote.total_members <= 1:
            if action == "station":
                return await interaction.response.send_modal(ChangeStationModal(self))
            await vote.execute()
            return await interaction.response.defer()
        self.ballots[guild] = vote
        try:
            await interaction.response.defer(ephemeral=True)
            if action == "station":
                casino = interaction.client.get_cog("Casino")
                if casino and (await casino.store.get_inventory(interaction.user.id)).get("radio_skip", 0):
                    if await casino.store.use_item(interaction.user.id, "radio_skip"):
                        self.ballots.pop(guild, None)
                        await interaction.followup.send("🎫 Пропуск использован. Выберите станцию.",
                                                        view=OpenChangeModalView(self), ephemeral=True)
                        return
            mentions = " ".join(f"<@{uid}>" for uid in vote.listeners)
            vote.message = await interaction.channel.send(
                content=mentions if len(mentions) <= 2000 else None, embed=vote.embed(), view=vote,
                allowed_mentions=discord.AllowedMentions(users=True, roles=False, everyone=False))
            await interaction.followup.send("Голосование открыто.", ephemeral=True)
        finally:
            if not vote.message and self.ballots.get(guild) is vote:
                self.ballots.pop(guild, None)


    async def _recover_voice(self, guild_id, vc):
        channel = vc.channel
        self.playback_ids.pop(guild_id, None)
        self.voice_clients.pop(guild_id, None)
        task = self.music.tasks.pop(guild_id, None)
        if task:
            query = self.music.active_query.pop(guild_id, None)
            if query:
                self.music.queues[guild_id].appendleft(query)
            self.music.current.pop(guild_id, None)
            self.music.finished.pop(guild_id, None)
            task.cancel()
        try:
            await vc.disconnect(force=True)
            for delay in (2, 8):
                await asyncio.sleep(delay)
                if not get_status("radio_enabled", True):
                    return
                if await self.connect_voice(channel):
                    break
            else:
                logger.error("Голос G4S: подключение не восстановлено")
                return
            if self.music.queues[guild_id]:
                self.music.tasks[guild_id] = asyncio.create_task(self.music.run(guild_id))
            else:
                await self.music.restore(guild_id)
        except Exception:
            logger.exception("Ошибка восстановления голоса G4S")
        finally:
            self.recoveries.pop(guild_id, None)
            await self.update_control_panel(guild_id)

    def _get_volume(self, guild_id: int) -> float:
        return self.volumes.get(guild_id, RADIO_DEFAULT_VOLUME)

    def _create_source(self, url: str, guild_id: int) -> PCMVolumeTransformer:
        raw = FFmpegPCMAudio(url, **FFMPEG_OPTIONS)
        return CheckedAudio(raw, volume=self._get_volume(guild_id))

    def monitor(self, guild_id, vc, source):
        previous = self.monitors.pop(guild_id, None)
        if previous:
            previous.cancel()
        self.monitors[guild_id] = asyncio.create_task(self._watch(guild_id, vc, source))

    def _blocked(self, vc):
        member = vc.channel.guild.me
        state = member.voice
        if state and (state.mute or state.self_mute):
            return "Микрофон бота отключён в Discord"
        if state and state.suppress and isinstance(vc.channel, discord.StageChannel):
            return "Бот в аудитории сцены. Пригласите его выступить"
        if not vc.channel.permissions_for(member).speak:
            return "У бота нет права «Говорить»"
        if vc.source and vc.source.volume == 0:
            return "Громкость 0%. Нажмите «Громкость»"

    async def _watch(self, guild_id, vc, source):
        previous = None
        next_report = time.monotonic() + 5
        last_state = None
        last_tick = -1
        waiting_since = None
        while vc.source is source and vc.is_connected():
            blocked = self._blocked(vc)
            if time.monotonic() >= next_report:
                connection = vc._connection
                listeners = sum(not member.bot for member in vc.channel.members)
                version = getattr(connection, "dave_protocol_version", None)
                ready = getattr(connection, "can_encrypt", False)
                state = (listeners, version, ready)
                tick = source.frames // 500
                if tick != last_tick and guild_id in self.music.finished:
                    last_tick = tick
                    await self.update_control_panel(guild_id)
                if listeners and version and not ready and not blocked and not vc.is_paused():
                    now = time.monotonic()
                    if waiting_since is None:
                        waiting_since = now
                    attempts = self.dave_attempts[guild_id]
                    if attempts < 2 and now - waiting_since >= (15 if attempts == 0 else 45):
                        if guild_id not in self.recoveries and self.voice_clients.get(guild_id) is vc:
                            logger.warning("Голос G4S: DAVE не готов, переподключение %d/2", attempts + 1)
                            self.dave_attempts[guild_id] += 1
                            self.recoveries[guild_id] = asyncio.create_task(self._recover_voice(guild_id, vc))
                            return
                else:
                    waiting_since = None
                    if ready or not listeners:
                        self.dave_attempts.pop(guild_id, None)
                if state != last_state:
                    await self.update_control_panel(guild_id)
                    logger.info("Голос G4S: слушателей %d, DAVE %s, готов %s, RTP seq %s, кадров %d",
                                *state, vc.sequence, source.frames)
                    if listeners and ready and vc.is_playing() and not blocked:
                        try:
                            await asyncio.wait_for(vc.ws.speak(discord.SpeakingState.voice), 3)
                        except Exception:
                            logger.exception("Голос G4S: не удалось подтвердить передачу звука")
                    if listeners and version and not ready:
                        logger.warning("Голос G4S: ожидается готовность DAVE")
                    last_state = state
                next_report = time.monotonic() + 5
            status = blocked or ("пауза" if vc.is_paused() else
                                 "есть звук PCM" if source.audible else "ожидание звука")
            if status != previous:
                logger.info("Аудио G4S: %s, кадров %d, громкость %.0f%%",
                            status, source.frames, source.volume * 100)
                previous = status
                await self.update_control_panel(guild_id)
            if vc.source is not source:
                return
            if vc.is_paused() or source.volume == 0:
                source.last_sound = time.monotonic()
            elif time.monotonic() - source.last_sound > 20:
                logger.warning("Нет звука 20 секунд, кадров %d. Останавливаю зависший источник.", source.frames)
                vc.stop()
                # Прерываем заблокированный read, чтобы сработал after.
                process = getattr(source.original, "_process", None)
                if process and process.poll() is None:
                    process.kill()
                return
            await asyncio.sleep(1)

    async def search_stations(self, query: str) -> list:
        url = f"{RADIO_API_BASE}/stations/search"
        params = {"name": query, "limit": 20, "hidebroken": "true", "order": "clickcount", "reverse": "true"}
        try:
            async with aiohttp.ClientSession() as session:
                async with session.get(url, params=params, timeout=10) as resp:
                    resp.raise_for_status()
                    stations = await resp.json()
                    results = []
                    seen_names = set()
                    for st in stations:
                        if st.get("lastcheckok", 1) == 0: continue
                        stream_url = st.get("url_resolved") or st.get("url")
                        if not stream_url or not stream_url.startswith(("http://", "https://")): continue
                        if _classify_url(stream_url) is not True: continue
                        name = st.get("name", "Неизвестная станция")
                        if name.lower() in seen_names: continue
                        seen_names.add(name.lower())
                        results.append({"name": name, "url": stream_url})
                        if len(results) >= 5: break
                    return results
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError):
            logger.warning("Поиск радиостанции «%s» завершился ошибкой.", query, exc_info=True)
            return []

    async def resolve_station(self, query: str):
        query = query.strip()
        if query.casefold() == FALLBACK_STATION.casefold():
            return FALLBACK_STATION, RECORD_STREAM
        if query.startswith(("http://", "https://")):
            return (query, query)
        st = await self.search_stations(query)
        if st:
            return (st[0]["name"], st[0]["url"])
        return None

    async def connect_voice(self, channel: discord.VoiceChannel):
        guild_id = channel.guild.id
        vc = self.voice_clients.get(guild_id)
        if vc and vc.is_connected():
            if vc.channel.id != channel.id:
                try: await vc.move_to(channel)
                except discord.DiscordException:
                    logger.exception("Не удалось переместить радио в голосовой канал %s.", channel.id)
                    return None
            return vc
        try:
            vc = await channel.connect(timeout=25, reconnect=True, self_deaf=False, self_mute=False)
            self.voice_clients[guild_id] = vc
            return vc
        except Exception:
            logger.exception("Не удалось подключить радио к голосовому каналу %s.", channel.id)
            return None

    async def disconnect_voice(self, guild_id: int) -> str:
        recovery = self.recoveries.get(guild_id)
        if recovery:
            recovery.cancel()
            await asyncio.gather(recovery, return_exceptions=True)
            self.recoveries.pop(guild_id, None)
        self.dave_attempts.pop(guild_id, None)
        self.music.cancel(guild_id)
        vc = self.voice_clients.get(guild_id)
        self.playback_ids.pop(guild_id, None)
        self.fallback_guilds.discard(guild_id)
        if vc and vc.is_connected():
            if vc.is_playing() or vc.is_paused(): vc.stop()
            await vc.disconnect()
        self.voice_clients.pop(guild_id, None)
        self.current_stations.pop(guild_id, None)
        self.current_urls.pop(guild_id, None)
        task = self.retry_tasks.get(guild_id)
        if task and not task.done(): task.cancel()
        await self.update_control_panel(guild_id)
        return "🔌 Бот отключён."

    async def _notify(self, text: str):
        if not (self.bot and RADIO_TEXT_CHANNEL_ID): return
        try:
            channel = self.bot.get_channel(RADIO_TEXT_CHANNEL_ID)
            if channel: await channel.send(text)
        except: pass

    def _start_playback(self, vc, guild_id, name, url):
        stream = RadioPipe(url)
        try:
            raw = FFmpegPCMAudio(
                stream, pipe=True,
                before_options=("-loglevel error -protocol_whitelist pipe,fd "
                                "-format_whitelist aac,mp3,ogg,flac,wav,mov,matroska,asf,mpegts,ac3"),
                options="-vn",
            )
            source = CheckedAudio(raw, volume=self._get_volume(guild_id))
            source.stream = stream
        except Exception:
            stream.close()
            raise
        playback_id = object()
        started_at = time.monotonic()
        self.playback_ids[guild_id] = playback_id
        try:
            vc.play(source, after=lambda error: self.bot.loop.call_soon_threadsafe(
                self._after_play, error, guild_id, name, url, playback_id, started_at
            ))
            self.monitor(guild_id, vc, source)
        except Exception:
            self.playback_ids.pop(guild_id, None)
            source.cleanup()
            raise

    def _after_play(self, error, guild_id, name, url, playback_id, started_at):
        if self.playback_ids.get(guild_id) is not playback_id:
            return
        self.playback_ids.pop(guild_id, None)
        asyncio.create_task(self.update_control_panel(guild_id))
        if time.monotonic() - started_at >= 60:
            self.retry_count[guild_id] = 0
        logger.warning("Поток радио «%s» завершился (%s). Пробую восстановить.", name, error or "конец потока")
        asyncio.create_task(self._retry_stream(guild_id, name, url))

    async def _play_fallback(self, guild_id: int, failed_url: str | None = None) -> bool:
        logger.info(f"Запуск резервной станции: {FALLBACK_STATION}")
        stations = [station for station in await self.search_stations(FALLBACK_STATION)
                    if station["url"] != failed_url]
        if guild_id in self.music.tasks:
            return False
        if stations:
            name = stations[0]["name"]
            url = stations[0]["url"]
            vc = self.voice_clients.get(guild_id)
            if vc and vc.is_connected():
                try:
                    self._start_playback(vc, guild_id, name, url)
                    self.current_stations[guild_id] = name
                    self.current_urls[guild_id] = url
                    self.fallback_guilds.add(guild_id)
                    self.retry_count[guild_id] = 0
                    self.retry_tasks.pop(guild_id, None)
                    await self.update_control_panel(guild_id)
                    await self._notify(f"⚠️ Станция по умолчанию была недоступна. Включена резервная: **{name}**")
                    return True
                except Exception as e:
                    logger.error(f"Ошибка запуска резервной станции: {e}")
        await self._notify("❌ Все радиостанции недоступны.")
        return False

    async def _retry_stream(self, guild_id: int, name: str, url: str):
        if guild_id in self.music.tasks: return
        if guild_id in self.retry_tasks and not self.retry_tasks[guild_id].done(): return
        task = asyncio.create_task(self._retry_loop(guild_id, name, url))
        self.retry_tasks[guild_id] = task

    async def _retry_loop(self, guild_id: int, name: str, url: str):
        attempt = self.retry_count.get(guild_id, 0)
        while attempt < MAX_RETRIES:
            attempt += 1
            self.retry_count[guild_id] = attempt
            await asyncio.sleep(RETRY_DELAY)
            vc = self.voice_clients.get(guild_id)
            if not vc or not vc.is_connected():
                await self._reconnect_voice(guild_id)
                vc = self.voice_clients.get(guild_id)
                if not vc or not vc.is_connected(): continue
            
            if attempt >= 2:
                stations = await self.search_stations(name)
                if stations: url = stations[0]["url"]

            try:
                self._start_playback(vc, guild_id, name, url)
                self.current_stations[guild_id] = name
                self.current_urls[guild_id] = url
                self.retry_tasks.pop(guild_id, None)
                await self.update_control_panel(guild_id)
                await self._notify(f"🔄 Радио «{name}» перезапущено.")
                return
            except Exception:
                logger.exception("Не удалось перезапустить поток «%s».", name)

        self.current_stations.pop(guild_id, None)
        self.current_urls.pop(guild_id, None)
        if guild_id not in self.fallback_guilds and await self._play_fallback(guild_id, url):
            return
        await self.update_control_panel(guild_id)
        await self._notify(f"⚠️ Не удалось восстановить поток «{name}».")

    async def _reconnect_voice(self, guild_id: int):
        if not RADIO_VOICE_CHANNEL_ID: return
        channel = self.bot.get_channel(RADIO_VOICE_CHANNEL_ID) if self.bot else None
        if not channel: return
        try:
            self.voice_clients.pop(guild_id, None)
            await self.connect_voice(channel)
        except: pass

    async def play_url(self, guild_id: int, url: str, name: str, notify_channel_id: int = None) -> bool:
        vc = self.voice_clients.get(guild_id)
        if not vc or not vc.is_connected(): return False
        try:
            checked_url(url)
        except ValueError:
            return False
        retry_task = self.retry_tasks.pop(guild_id, None)
        if retry_task and not retry_task.done():
            retry_task.cancel()
        if guild_id in self.music.tasks:
            self.current_stations[guild_id] = name
            self.current_urls[guild_id] = url
            return True
        if vc.is_playing() or vc.is_paused():
            self.playback_ids.pop(guild_id, None)
            vc.stop()
        try:
            self._start_playback(vc, guild_id, name, url)
            self.current_stations[guild_id] = name
            self.current_urls[guild_id] = url
            self.retry_count[guild_id] = 0
            self.fallback_guilds.discard(guild_id)
            return True
        except Exception:
            logger.exception("Не удалось запустить радио «%s».", name)
            return False

    async def set_volume(self, guild_id: int, percent: int) -> str:
        if percent < 0 or percent > 200: return "❌ Громкость должна быть 0–200%."
        volume = percent / 100.0
        self.volumes[guild_id] = volume
        vc = self.voice_clients.get(guild_id)
        if vc and vc.source and isinstance(vc.source, PCMVolumeTransformer):
            vc.source.volume = volume
        return f"🔊 Громкость: **{percent}%**"

    async def auto_start(self, bot):
        self.bot = bot
        if not get_status("radio_enabled", True):
            logger.info("Автозапуск радио отключён в настройках.")
            return
        if not RADIO_VOICE_CHANNEL_ID:
            logger.warning("Радио не запущено: RADIO_VOICE_CHANNEL_ID не задан.")
            return
        await bot.wait_until_ready()
        channel = bot.get_channel(RADIO_VOICE_CHANNEL_ID)
        if not channel:
            try: channel = await bot.fetch_channel(RADIO_VOICE_CHANNEL_ID)
            except discord.HTTPException:
                logger.exception("Не удалось получить голосовой канал радио %s.", RADIO_VOICE_CHANNEL_ID)
                return
        if not isinstance(channel, (discord.VoiceChannel, discord.StageChannel)):
            logger.warning("RADIO_VOICE_CHANNEL_ID указывает на неголосовой канал.")
            return

        vc = await self.connect_voice(channel)
        if not vc: return
        guild_id = channel.guild.id

        if guild_id in self.music.tasks or (vc.is_playing() and self.current_urls.get(guild_id)):
            if RADIO_TEXT_CHANNEL_ID:
                await self.ensure_control_panel(bot, RADIO_TEXT_CHANNEL_ID)
            return

        if RADIO_DEFAULT_STATION:
            resolved = await self.resolve_station(RADIO_DEFAULT_STATION)
            if resolved:
                name, url = resolved
                if not await self.play_url(guild_id, url, name, notify_channel_id=RADIO_TEXT_CHANNEL_ID):
                    await self._play_fallback(guild_id)
            else:
                logger.warning(f"Станция по умолчанию '{RADIO_DEFAULT_STATION}' не найдена. Включаю резервную.")
                await self._play_fallback(guild_id)
        else:
            await self._play_fallback(guild_id)

        if RADIO_TEXT_CHANNEL_ID: await self.ensure_control_panel(bot, RADIO_TEXT_CHANNEL_ID)

    def _build_embed(self, guild_id: int) -> discord.Embed:
        current = self.current_stations.get(guild_id, "Ничего не играет")
        vc = self.voice_clients.get(guild_id)
        if vc and vc.is_playing():
            status = self._blocked(vc)
            if (not status and getattr(vc._connection, "dave_protocol_version", 0)
                    and not vc._connection.can_encrypt and any(not m.bot for m in vc.channel.members)):
                status = "⚠️ DAVE не готов" if self.dave_attempts[guild_id] >= 2 else "⏳ Подключение DAVE"
            if not status:
                source = vc.source
                audible = getattr(source, "audible", False) and time.monotonic() - source.last_sound < 5
                status = "▶ Играет" if audible else "⏳ Ожидание звука"
        elif vc and vc.is_paused(): status = "⏸️ Пауза"
        else: status = "⏹️ Остановлено"
        music = guild_id in self.music.finished
        searching = guild_id in self.music.tasks and not music
        station = "Прямой эфир" if current.startswith(("http://", "https://")) else current
        title = self.music.current[guild_id] if music else station
        name, _, provider = title.rpartition(" · ") if music else (station, "", "")
        listeners = sum(not m.bot for m in vc.channel.members) if vc and vc.is_connected() else 0
        embed = discord.Embed(title=discord.utils.escape_markdown(name or title)[:250],
                              color=0xDC1425 if vc and vc.is_playing() else 0x999693)
        embed.set_author(name="G4S   /   " + (provider or "РАДИО"))
        embed.description = status
        if searching:
            embed.description += "   ·   🔎 Ищу трек…"
        if music and vc and vc.source:
            source = vc.source
            cover = getattr(source, "thumbnail", None)
            if isinstance(cover, str) and cover.startswith("https://") and len(cover) < 2000:
                embed.set_thumbnail(url=cover)
            seconds = source.frames // 50
            duration = getattr(source, "duration", None)
            if isinstance(duration, (float, int)) and duration >= 1:
                total = int(duration)
                seconds = min(seconds, total)
                position = round(15 * seconds / total)
                bar = "━" * position + "●" + "─" * (15 - position)
                embed.description += f"\n`{seconds // 60}:{seconds % 60:02} {bar} {total // 60}:{total % 60:02}`"
            else:
                embed.description += f"   ·   `{seconds // 60}:{seconds % 60:02}`"
        queue = self.music.queues.get(guild_id, ())
        volume = round(self._get_volume(guild_id) * 100)
        embed.add_field(name="Громкость", value=f"🔊 {volume}%")
        embed.add_field(name="Слушатели", value=str(listeners))
        embed.add_field(name="В очереди", value=str(len(queue)))
        if queue:
            upcoming = "Трек по ссылке" if "://" in queue[0].query else queue[0].query
            embed.set_footer(text="Далее   •   " + upcoming[:90])
        elif music:
            embed.set_footer(text="После трека   •   " + station[:90])
        return embed

    async def _panel_payload(self, guild_id, *, initial=False):
        embed = self._build_embed(guild_id)
        vc = self.voice_clients.get(guild_id)
        moving = bool(vc and vc.is_playing())
        key = (embed.title, embed.author.name, moving)
        payload = {"embed": embed}
        if initial or self.banner_keys.get(guild_id) != key:
            try:
                title = discord.utils.remove_markdown(embed.title.replace("\\", ""))
                stream = await asyncio.to_thread(render_banner, title, moving)
                payload["attachments"] = [discord.File(stream, filename="g4s.gif")]
            except Exception:
                logger.exception("Не удалось создать баннер G4S")
                payload["attachments"] = []
                return payload, None
        embed.set_image(url="attachment://g4s.gif")
        return payload, key

    async def ensure_control_panel(self, bot, channel_id: int):
        async with self.panel_locks[channel_id]:
            await self._find_panel(bot, channel_id)

    async def _find_panel(self, bot, channel_id):
        channel = bot.get_channel(channel_id)
        if not channel:
            try: channel = await bot.fetch_channel(channel_id)
            except: return
        guild_id = channel.guild.id
        payload, key = await self._panel_payload(guild_id, initial=True)
        view = RadioControlView(self)
        async for msg in channel.history(limit=50):
            if msg.author == bot.user and msg.components:
                for row in msg.components:
                    for comp in row.children:
                        if hasattr(comp, "custom_id") and comp.custom_id == "radio_change":
                            try:
                                msg = await msg.edit(**payload, view=view)
                            except discord.NotFound:
                                payload, key = await self._panel_payload(guild_id, initial=True)
                                continue
                            self.banner_keys[guild_id] = key
                            self.panel_state[guild_id] = payload["embed"].to_dict()
                            self.control_messages[guild_id] = msg
                            self.control_views[guild_id] = view
                            return
        files = payload.pop("attachments", [])
        msg = await channel.send(**payload, files=files, view=view)
        self.banner_keys[guild_id] = key
        self.panel_state[guild_id] = payload["embed"].to_dict()
        self.control_messages[guild_id] = msg
        self.control_views[guild_id] = view

    async def update_control_panel(self, guild_id: int):
        if guild_id not in self.control_messages:
            return
        self.panel_dirty.add(guild_id)
        task = self.panel_tasks.get(guild_id)
        if not task or task.done():
            self.panel_tasks[guild_id] = asyncio.create_task(self._flush_panel(guild_id))

    async def _flush_panel(self, guild_id):
        while guild_id in self.panel_dirty:
            await asyncio.sleep(2)
            async with self.panel_locks[RADIO_TEXT_CHANNEL_ID]:
                self.panel_dirty.discard(guild_id)
                msg = self.control_messages.get(guild_id)
                if not msg:
                    return
                payload, key = await self._panel_payload(guild_id)
                state = payload["embed"].to_dict()
                if self.panel_state.get(guild_id) == state and "attachments" not in payload:
                    continue
                try:
                    try:
                        self.control_messages[guild_id] = await msg.edit(**payload)
                        self.panel_state[guild_id] = state
                        self.banner_keys[guild_id] = key
                    except discord.NotFound:
                        await self._find_panel(self.bot, RADIO_TEXT_CHANNEL_ID)
                except discord.HTTPException:
                    logger.exception("Ошибка обновления панели радио")

class OpenChangeModalView(ui.View):
    def __init__(self, radio_manager: RadioManager):
        super().__init__(timeout=120)
        self.radio_manager = radio_manager

    @ui.button(label="Выбрать станцию", style=discord.ButtonStyle.primary)
    async def open_modal(self, interaction: discord.Interaction, button: ui.Button):
        if not await _ensure_user_in_bot_voice(interaction, self.radio_manager): return
        await interaction.response.send_modal(ChangeStationModal(self.radio_manager))
        self.stop()

class RadioChangeVoteView(ui.View):
    labels = {"station": "сменить станцию", "pause": "поставить на паузу",
              "resume": "продолжить воспроизведение", "skip": "пропустить трек"}

    def __init__(self, manager, interaction, channel, action="station"):
        super().__init__(timeout=120)
        self.manager = manager
        self.original = interaction
        self.guild = interaction.guild_id
        self.channel = channel
        self.action = action
        self.track = manager.music.finished.get(self.guild)
        self.listeners = {member.id for member in channel.members if not member.bot}
        self.total_members = len(self.listeners)
        self.required = self.total_members // 2 + 1
        self.votes = {}
        self.message = None
        self.lock = asyncio.Lock()
        self.deadline = time.monotonic() + 120

    def valid(self):
        vc = self.manager.voice_clients.get(self.guild)
        if not vc or not vc.is_connected() or vc.channel != self.channel:
            return False
        if self.action == "station":
            return True
        if not self.track or self.track.done() or self.manager.music.finished.get(self.guild) is not self.track:
            return False
        return vc.is_paused() if self.action == "resume" else vc.is_playing()

    def embed(self):
        embed = discord.Embed(title="Голосование G4S",
                              description=f"{self.original.user.mention} предлагает **{self.labels[self.action]}**.\nНужно голосов за: **{self.required} из {self.total_members}**.",
                              color=0xDC1425)
        yes = sum(self.votes.values())
        embed.add_field(name="За", value=str(yes))
        embed.add_field(name="Против", value=str(len(self.votes) - yes))
        embed.add_field(name="Не голосовали", value=str(self.total_members - len(self.votes)))
        embed.set_footer(text="На голосование отведено 2 минуты")
        return embed

    async def execute(self):
        if self.action == "station":
            await self.original.followup.send("Смена одобрена. Выберите станцию.",
                                              view=OpenChangeModalView(self.manager), ephemeral=True)
            return
        vc = self.manager.voice_clients[self.guild]
        if self.action == "skip":
            vc.stop()
        elif self.action == "pause":
            vc.pause()
        else:
            vc.resume()
        await self.manager.update_control_panel(self.guild)

    async def close_poll(self):
        self.stop()
        if self.manager.ballots.get(self.guild) is self:
            self.manager.ballots.pop(self.guild)
        if self.message:
            try:
                await self.message.delete()
            except discord.HTTPException:
                pass

    async def cast(self, interaction, choice):
        user = interaction.user
        if user.id not in self.listeners or not user.voice or user.voice.channel != self.channel:
            return await interaction.response.send_message("Голосуют слушатели, которые были в канале при старте и находятся в нём сейчас.", ephemeral=True)
        await interaction.response.defer(ephemeral=True, thinking=True)
        async with self.lock:
            if self.is_finished() or time.monotonic() >= self.deadline or not self.valid():
                await self.close_poll()
                return await interaction.followup.send("Голосование уже неактуально.", ephemeral=True)
            self.votes[user.id] = choice
            yes = sum(self.votes.values())
            if yes >= self.required or yes + self.total_members - len(self.votes) < self.required:
                self.stop()
                try:
                    if yes >= self.required:
                        await self.execute()
                        result = "Решение принято."
                    else:
                        result = "Предложение отклонено."
                finally:
                    await self.close_poll()
                await interaction.followup.send(result, ephemeral=True)
            else:
                await interaction.followup.send("Голос учтён.", ephemeral=True)
                await interaction.message.edit(embed=self.embed())

    @ui.button(label="Я за", style=discord.ButtonStyle.success, custom_id="radio_vote_yes")
    async def vote_yes(self, interaction, button):
        await self.cast(interaction, True)

    @ui.button(label="Я против", style=discord.ButtonStyle.danger, custom_id="radio_vote_no")
    async def vote_no(self, interaction, button):
        await self.cast(interaction, False)

    async def on_timeout(self):
        async with self.lock:
            await self.close_poll()


class ChangeStationModal(ui.Modal, title="Смена радиостанции"):
    station = ui.TextInput(label="Название станции или URL", placeholder="Radio Record, Europa Plus или https://...", required=True, max_length=200)

    def __init__(self, radio_manager: RadioManager):
        super().__init__()
        self.radio_manager = radio_manager

    async def on_submit(self, interaction: discord.Interaction):
        if not await _ensure_user_in_bot_voice(interaction, self.radio_manager): return
        await interaction.response.defer(ephemeral=True)
        query = self.station.value.strip()
        
        if query.startswith(("http://", "https://")):
            if _classify_url(query) is False or urlparse(query).path.lower().endswith(".m3u8"):
                await interaction.followup.send(f"❌ Нужна публичная HTTP(S)-ссылка на аудиопоток.", ephemeral=True)
                return
            ok = await self.radio_manager.play_url(interaction.guild_id, query, query, notify_channel_id=RADIO_TEXT_CHANNEL_ID)
            if ok: await interaction.followup.send("📻 Радио включится после очереди." if interaction.guild_id in self.radio_manager.music.tasks else "📻 Выбран прямой поток.", ephemeral=True)
            else: await interaction.followup.send("❌ Не удалось запустить поток.", ephemeral=True)
            await self.radio_manager.update_control_panel(interaction.guild_id)
            return

        stations = await self.radio_manager.search_stations(query)
        if not stations:
            await interaction.followup.send(f"❌ Станция не найдена.", ephemeral=True)
            return

        if len(stations) == 1:
            ok = await self.radio_manager.play_url(interaction.guild_id, stations[0]["url"], stations[0]["name"], notify_channel_id=RADIO_TEXT_CHANNEL_ID)
            if ok: await interaction.followup.send("📻 Станция включится после очереди." if interaction.guild_id in self.radio_manager.music.tasks else f"📻 Выбрана станция **{stations[0]['name']}**", ephemeral=True)
            else: await interaction.followup.send("❌ Не удалось запустить поток.", ephemeral=True)
            await self.radio_manager.update_control_panel(interaction.guild_id)
        else:
            view = StationSelectView(self.radio_manager, stations)
            await interaction.followup.send(f"Найдено несколько станций. Выберите нужную:", view=view, ephemeral=True)

class StationSelect(ui.Select):
    def __init__(self, radio_manager: RadioManager, stations: list):
        self.radio_manager = radio_manager
        self.stations = stations
        options = [discord.SelectOption(label=st["name"][:100], value=str(i)) for i, st in enumerate(stations)]
        super().__init__(placeholder="Выберите радиостанцию...", options=options)

    async def callback(self, interaction: discord.Interaction):
        if not await _ensure_user_in_bot_voice(interaction, self.radio_manager): return
        await interaction.response.defer(ephemeral=True)
        idx = int(self.values[0])
        station = self.stations[idx]
        ok = await self.radio_manager.play_url(interaction.guild_id, station["url"], station["name"], notify_channel_id=RADIO_TEXT_CHANNEL_ID)
        if ok:
            await interaction.followup.send("📻 Станция включится после очереди." if interaction.guild_id in self.radio_manager.music.tasks else f"📻 Выбрана станция **{station['name']}**", ephemeral=True)
            await self.radio_manager.update_control_panel(interaction.guild_id)
            self.disabled = True
            try:
                await interaction.message.edit(view=None)
            except discord.NotFound:
                pass
        else:
            await interaction.followup.send("❌ Не удалось запустить поток.", ephemeral=True)

class StationSelectView(ui.View):
    def __init__(self, radio_manager: RadioManager, stations: list):
        super().__init__(timeout=60)
        self.add_item(StationSelect(radio_manager, stations))

class VolumeModal(ui.Modal, title="Громкость радио"):
    level = ui.TextInput(label="Громкость (0–200%)", placeholder="Например: 50", required=True, min_length=1, max_length=3)

    def __init__(self, radio_manager: RadioManager):
        super().__init__()
        self.radio_manager = radio_manager

    async def on_submit(self, interaction: discord.Interaction):
        if not await _ensure_user_in_bot_voice(interaction, self.radio_manager): return
        try: percent = int(self.level.value.strip().rstrip("%"))
        except ValueError:
            await interaction.response.send_message("❌ Введите целое число от 0 до 200.", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True)
        result = await self.radio_manager.set_volume(interaction.guild_id, percent)
        await interaction.followup.send(result, ephemeral=True)
        await self.radio_manager.update_control_panel(interaction.guild_id)

class RadioControlView(MusicControls):
    async def in_voice(self, interaction):
        return await _ensure_user_in_bot_voice(interaction, self.radio_manager)

    def __init__(self, radio_manager: RadioManager):
        super().__init__(timeout=None)
        self.radio_manager = radio_manager

    @ui.button(label="Станция", emoji="📻", style=discord.ButtonStyle.secondary, custom_id="radio_change", row=0)
    async def change_station(self, interaction: discord.Interaction, button: ui.Button):
        if not await _ensure_user_in_bot_voice(interaction, self.radio_manager): return
        await self.radio_manager.request_action(interaction, "station")

    @ui.button(label="Громкость", emoji="🔊", style=discord.ButtonStyle.secondary, custom_id="radio_volume", row=1)
    async def volume(self, interaction: discord.Interaction, button: ui.Button):
        if not await _ensure_user_in_bot_voice(interaction, self.radio_manager): return
        await interaction.response.send_modal(VolumeModal(self.radio_manager))
