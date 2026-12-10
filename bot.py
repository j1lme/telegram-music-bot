# Telegram music bot
import asyncio
import logging
import os
import re
import secrets
import signal
import tempfile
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
from ytmusicapi import YTMusic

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
        if not title or row.get("isAvailable") is False or video_id in seen:
            continue

        seen.add(video_id)
        artists = ", ".join(
            artist["name"]
            for artist in (row.get("artists") or [])
            if artist.get("name")
        )
        songs.append((video_id, title, artists))

        if len(songs) >= MAX_RESULTS:
            break

    return songs


async def make_mp3(video_id, folder):
    process = await asyncio.create_subprocess_exec(
        "yt-dlp",
        "--ignore-config",
        "--no-playlist",
        "--no-progress",
        "--socket-timeout", "15",
        "--retries", "1",
        "--max-filesize", "60M",
        "-f", "bestaudio",
        "-x",
        "--audio-format", "mp3",
        "--audio-quality", "192K",
        "-o", str(folder / "track.%(ext)s"),
        "--",
        f"https://www.youtube.com/watch?v={video_id}",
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
        await process.wait()
        raise

    if process.returncode:
        log.warning("yt-dlp: %s", stderr.decode(errors="replace")[-1200:])
        return None

    mp3 = folder / "track.mp3"
    return mp3 if mp3.is_file() else None


@dp.message(CommandStart())
async def start(message: Message):
    await message.answer(
        "Напиши название песни или имя исполнителя. "
        "Нажми на трек в результатах — пришлю MP3, если запись доступна."
    )


@dp.message(F.text, ~F.text.startswith("/"))
async def search(message: Message):
    if not message.from_user:
        return

    query = (message.text or "").strip()[:160]
    if not query:
        return

    if search_slots.locked():
        await message.answer("Сейчас много запросов. Попробуй ещё раз чуть позже.")
        return

    try:
        async with search_slots:
            songs = await asyncio.to_thread(find_songs, query)
    except Exception:
        log.exception("Ошибка поиска в YouTube Music")
        await message.answer("YouTube Music не ответил. Попробуй ещё раз.")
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
async def send_mp3(callback: CallbackQuery):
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
        await callback.answer("Запусти свой поиск, чтобы выбрать песню.", show_alert=True)
        return

    if user_id in active_downloads:
        await callback.answer("Твой предыдущий трек ещё готовится.", show_alert=True)
        return
    if download_slots.locked():
        await callback.answer("Бот занят другими треками. Нажми ещё раз чуть позже.",
                              show_alert=True)
        return

    active_downloads.add(user_id)
    try:
        async with download_slots:
            await callback.answer("Готовлю MP3…")
            with tempfile.TemporaryDirectory() as temp:
                mp3 = await make_mp3(video_id, Path(temp))
                if not mp3:
                    await message.answer(
                        "Этот трек нашёлся, но получить аудио не удалось. "
                        "Попробуй другую версию из списка."
                    )
                    return

                if mp3.stat().st_size > MAX_MP3_BYTES:
                    await message.answer("MP3 слишком большой для отправки ботом.")
                    return

                await message.answer_audio(
                    audio=FSInputFile(mp3),
                    title=title[:64],
                    performer=artists[:64] or None,
                    caption=BOT_TAG,
                    request_timeout=120,
                )
    except (OSError, asyncio.TimeoutError, TelegramAPIError):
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
    asyncio.run(main())
