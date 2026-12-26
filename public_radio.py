"""Open radio streams on public addresses only. FFmpeg receives audio via stdin."""
import asyncio
import ipaddress
import logging
import socket
from concurrent.futures import CancelledError, TimeoutError

import aiohttp
from yarl import URL

log = logging.getLogger(__name__)


def check_address(host):
    address = ipaddress.ip_address(host)
    if getattr(address, "ipv4_mapped", None):
        address = address.ipv4_mapped
    if (not address.is_global or address.is_multicast or address.is_reserved
            or address.is_loopback or address.is_link_local
            or getattr(address, "sixtofour", None) or getattr(address, "teredo", None)
            or (address.version == 6 and address in ipaddress.ip_network("64:ff9b::/96"))):
        raise ValueError("Разрешены только общедоступные адреса радиостанций.")


def checked_url(raw):
    url = URL(raw)
    if url.scheme not in ("http", "https") or not url.raw_host or url.user is not None:
        raise ValueError("Нужна публичная HTTP(S)-ссылка без логина и пароля.")
    if not url.port or "%" in url.raw_host or "\\" in url.raw_host:
        raise ValueError("Некорректный адрес станции.")
    if url.raw_host.rstrip(".").lower().endswith((".localhost", ".local", ".internal")) or url.raw_host.rstrip(".").lower() == "localhost":
        raise ValueError("Локальная станция недоступна.")
    if aiohttp.helpers.is_ip_address(url.raw_host):
        check_address(url.raw_host)
    return url


class PublicResolver(aiohttp.ThreadedResolver):
    async def resolve(self, host, port=0, family=socket.AF_INET):
        # The connector connects to these exact addresses without resolving twice.
        records = await super().resolve(host, port, family)
        for record in records:
            check_address(record["host"])
        return records


async def open_station(raw):
    url = checked_url(raw)
    connector = aiohttp.TCPConnector(resolver=PublicResolver(), use_dns_cache=False)
    session = aiohttp.ClientSession(connector=connector, timeout=aiohttp.ClientTimeout(
        total=None, connect=8, sock_read=12), trust_env=False, cookie_jar=aiohttp.DummyCookieJar())
    try:
        for _ in range(6):
            response = await session.get(url, allow_redirects=False)
            if response.status in (301, 302, 303, 307, 308):
                location = response.headers.get("Location")
                response.close()
                if not location:
                    raise ValueError("Нет адреса перенаправления.")
                url = checked_url(url.join(URL(location)))
                continue
            response.raise_for_status()
            if response.status not in (200, 206):
                raise ValueError("Нет аудиоданных.")
            if response.content_type in ("text/html", "application/json"):
                raise ValueError("Ссылка ведёт на страницу сайта.")
            if url.path.lower().endswith((".m3u", ".pls", ".m3u8")) or response.content_type in (
                    "audio/x-mpegurl", "application/vnd.apple.mpegurl", "audio/x-scpls"):
                playlist = bytearray()
                async for block in response.content.iter_chunked(4096):
                    playlist.extend(block)
                    if len(playlist) > 65536:
                        raise ValueError("Слишком большой плейлист.")
                response.close()
                lines = playlist.decode("utf-8-sig", "replace").splitlines()
                if any(line.startswith("#EXT-X-") for line in lines):
                    raise ValueError("Для радио укажите прямой поток MP3 или AAC вместо HLS.")
                link = next((line.split("=", 1)[-1] if line.lower().startswith("file1=") else line
                             for line in map(str.strip, lines)
                             if line.lower().startswith(("file1=", "https://", "http://"))), None)
                if not link:
                    raise ValueError("Нет прямого эфира в плейлисте.")
                url = checked_url(url.join(URL(link)))
                continue
            return session, response
        raise ValueError("Слишком много перенаправлений станции.")
    except BaseException:
        await session.close()
        raise


class RadioPipe:
    """Bridge the discord.py FFmpeg writer thread to the bot's event loop."""
    def __init__(self, url):
        self.loop = asyncio.get_running_loop()
        self.url = url
        self.session = None
        self.closed = False

    async def chunk(self, size):
        if self.closed:
            return b""
        if self.session is None:
            self.session, self.response = await asyncio.wait_for(open_station(self.url), 18)
            if self.closed:
                await self.session.close()
                return b""
        return await self.response.content.read(size)

    def read(self, size):
        if self.closed or self.loop.is_closed():
            return b""
        future = asyncio.run_coroutine_threadsafe(self.chunk(size), self.loop)
        try:
            chunk = future.result(timeout=22)
        except (CancelledError, TimeoutError, ValueError, aiohttp.ClientError, OSError) as exc:
            future.cancel()
            log.warning("Радиопоток остановлен (%s)", type(exc).__name__)
            chunk = b""
        if not chunk:
            self.close()
        return chunk

    def close(self):
        self.closed = True
        if self.session and not self.loop.is_closed():
            asyncio.run_coroutine_threadsafe(self.session.close(), self.loop)
