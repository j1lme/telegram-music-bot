import asyncio
import logging
import os
import re
import secrets
import signal
import subprocess
import sys
import tempfile
import json
from urllib.parse import urlsplit
from collections import OrderedDict
from pathlib import Path
from time import monotonic

from aiogram import Bot, Dispatcher, F
from aiogram.exceptions import TelegramAPIError
from aiogram.filters import CommandStart
from aiogram.types import (
    CallbackQuery,
    FSInputFile,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)


dp = Dispatcher()
log = logging.getLogger(__name__)

BOT_TAG = "@j1lmemusik_bot"
MAX_RESULTS = 8
MAX_MP3_BYTES = 49_000_000
RESULT_TTL = 20 * 60

results = OrderedDict()
search_slots = asyncio.Semaphore(4)
download_slots = asyncio.Semaphore(2)
active_downloads = set()


def find_songs(query):
    rows = YTMusic().search(query, filter="songs", limit=20)
    songs = []
    seen = set()

    for row in rows:
        video_id = row.get("videoId") or ""
        title = (row.get("title") or "").strip()

        if not re.fullmatch(r"[A-Za-z0-9_-]{11}", video_id):
            continue
        if not title or video_id in seen or row.get("isAvailable") is False:
            continue

        seen.add(video_id)
        artists = ", ".join(
            artist["name"]
            for artist in (row.get("artists") or [])
            if artist.get("name")
        )
        songs.append((video_id, title, artists))

        if len(songs) == MAX_RESULTS:
            break

    return songs


def download_and_convert(video_id, folder):
    from pytubefix import YouTube

    video = YouTube(f"https://www.youtube.com/watch?v={video_id}")
    stream = video.streams.get_audio_only()

    if stream is None:
        raise RuntimeError("YouTube не вернул аудиодорожку")

    source = stream.download(
        output_path=str(folder),
        filename=f"source.{stream.subtype}",
        timeout=20,
        max_retries=1,
    )
    if not source:
        raise RuntimeError("Аудиодорожка не сохранилась")

    subprocess.run(
        [
            "ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-y",
            "-i", source, "-vn", "-c:a", "libmp3lame", "-b:a", "192k",
            str(folder / "track.mp3"),
        ],
        check=True,
    )


async def make_mp3(video_id, folder):
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        str(Path(__file__).resolve()),
        "--download",
        video_id,
        str(folder),
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.PIPE,
        start_new_session=True,
    )

    try:
        _, stderr = await asyncio.wait_for(process.communicate(), timeout=120)
    except (asyncio.TimeoutError, asyncio.CancelledError):
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        await process.communicate()
        raise

    if process.returncode != 0:
        log.warning("pytubefix/ffmpeg: %s", stderr.decode(errors="replace")[-2000:])
        return None

    mp3 = folder / "track.mp3"
    return mp3 if mp3.is_file() and mp3.stat().st_size > 0 else None


@dp.message(CommandStart())
async def start(message: Message):
    await message.answer(
        "Вась, напиши название песни. "
        "Выбери трек из списка."
    )


@dp.message(F.text, ~F.text.startswith("/"))
async def search(message: Message):
    if not message.from_user:
        return

    query = (message.text or "").strip()[:160]
    if not query:
        return

    if search_slots.locked():
        await message.answer("Сейчас много запросов. Попробуй чуть позже.")
        return

    try:
        async with search_slots:
            songs = await asyncio.to_thread(find_songs, query)
    except Exception:
        log.exception("Ошибка поиска в YouTube Music")
        await message.answer("Не удалось выполнить поиск. Попробуй ещё раз.")
        return

    if not songs:
        await message.answer(
            "Песни не нашлись. Попробуй ввести исполнителя и название вместе."
        )
        return

    buttons = []
    for video_id, title, artists in songs:
        key = secrets.token_hex(8)
        results[key] = (
            monotonic() + RESULT_TTL,
            message.chat.id,
            message.from_user.id,
            video_id,
            title,
            artists,
        )
        while len(results) > 1000:
            results.popitem(last=False)

        label = f"{artists} — {title}" if artists else title
        buttons.append([
            InlineKeyboardButton(text=label[:70], callback_data=f"mp3:{key}")
        ])

    await message.answer(
        "Выбери песню:",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons),
    )


@dp.callback_query(F.data.regexp(r"^mp3:[a-f0-9]{16}$"))
async def send_mp3(callback: CallbackQuery, bot: Bot):
    message = callback.message
    if not isinstance(message, Message) or not callback.data:
        await callback.answer("Список недоступен.", show_alert=True)
        return

    key = callback.data.split(":", 1)[1]
    item = results.get(key)
    if not item or item[0] < monotonic():
        results.pop(key, None)
        await callback.answer("Список устарел. Поищи заново.", show_alert=True)
        return

    _, chat_id, user_id, video_id, title, artists = item
    if chat_id != message.chat.id or user_id != callback.from_user.id:
        await callback.answer("Сначала запусти свой поиск.", show_alert=True)
        return

    if user_id in active_downloads or download_slots.locked():
        await callback.answer("Бот уже готовит аудио. Попробуй чуть позже.",
                              show_alert=True)
        return

    active_downloads.add(user_id)
    try:
        async with download_slots:
            await callback.answer("Готовлю MP3…")

            with tempfile.TemporaryDirectory() as temp:
                mp3 = await make_mp3(video_id, Path(temp))
                if mp3 is None:
                    await message.answer(
                        "Песня нашлась, но получить аудио не удалось."
                    )
                    return

                if mp3.stat().st_size > MAX_MP3_BYTES:
                    await message.answer("MP3 слишком большой для отправки.")
                    return

                await bot.send_audio(
                    chat_id=chat_id,
                    audio=FSInputFile(mp3),
                    title=title[:64],
                    performer=artists[:64] or None,
                    caption=BOT_TAG,
                    request_timeout=120,
                )
    except asyncio.TimeoutError:
        log.warning("pytubefix/ffmpeg: превышено время ожидания")
        await message.answer("Подготовка MP3 заняла слишком много времени.")
    except (OSError, TelegramAPIError):
        log.exception("Ошибка подготовки или отправки MP3")
        await message.answer("Не удалось подготовить или отправить MP3.")
    finally:
        active_downloads.discard(user_id)


async def main():
    token = os.getenv("BOT_TOKEN", "").strip()
    if not token:
        raise SystemExit("В Railway не задана переменная BOT_TOKEN.")

    async with Bot(token=token) as bot:
        await dp.start_polling(bot)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    if len(sys.argv) == 4 and sys.argv[1] == "--download":
        download_and_convert(sys.argv[2], Path(sys.argv[3]))
    else:
        asyncio.run(main())
