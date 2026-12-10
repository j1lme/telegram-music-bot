# Telegram music bot
import asyncio
import logging
import os
import re
from urllib.parse import urlsplit

import aiohttp
from aiogram import Bot, Dispatcher, F
from aiogram.exceptions import TelegramBadRequest, TelegramNetworkError
from aiogram.filters import CommandStart
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
    URLInputFile,
)

dp = Dispatcher()
JAMENDO_API = "https://api.jamendo.com/v3.0/tracks/"


def normalize(text):
    return " ".join(re.findall(r"\w+", text.casefold().replace("ё", "е")))


def label(track):
    return f"{track['artist_name']} — {track['name']}"


async def find_tracks(jamendo, client_id, **params):
    async with jamendo.get(
        JAMENDO_API,
        params={
            "client_id": client_id,
            "format": "json",
            "audiodlformat": "mp32",
            **params,
        },
    ) as response:
        response.raise_for_status()
        data = await response.json()

    if data.get("headers", {}).get("status") != "success":
        raise ValueError("Ошибка Jamendo API")

    return data.get("results", [])


async def send_track(message, track):
    page = track.get("shareurl") or track.get("shorturl") or ""
    download = track.get("audiodownload") or ""
    license_url = track.get("license_ccurl") or ""

    audio_url = urlsplit(download)
    host = audio_url.hostname or ""
    license_info = urlsplit(license_url)

    can_share = (
        page
        and track.get("audiodownload_allowed") is True
        and audio_url.scheme == "https"
        and (host == "jamendo.com" or host.endswith(".jamendo.com"))
        and license_info.scheme in {"http", "https"}
        and license_info.hostname in {"creativecommons.org", "www.creativecommons.org"}
        and re.fullmatch(
            r"/licenses/by(?:-nc)?(?:-sa|-nd)?/\d+\.\d+(?:/[a-z-]+)?/?",
            license_info.path,
        )
    )

    if not can_share:
        await message.answer(
            "Этот трек нельзя отправить файлом. Попробуй выбрать другой."
        )
        return

    try:
        await message.answer_audio(
            audio=URLInputFile(download, filename="track.mp3", timeout=60),
            title=track["name"],
            performer=track["artist_name"],
            caption=f"Источник: Jamendo\n{page}\nЛицензия: {license_url}",
        )
    except (
        TelegramBadRequest,
        TelegramNetworkError,
        aiohttp.ClientError,
        asyncio.TimeoutError,
    ):
        await message.answer(
            "Не удалось загрузить аудио. Попробуй ещё раз или выбери другой трек."
        )


@dp.message(CommandStart())
async def start(message: Message):
    await message.answer(
        "Вась, напиши исполнителя и название песни."
    )


@dp.message(F.text, ~F.text.startswith("/"))
async def search(message: Message, jamendo: aiohttp.ClientSession, client_id: str):
    query = (message.text or "").strip()
    key = normalize(query)
    if not key:
        return

    try:
        tracks = await find_tracks(jamendo, client_id, search=query, limit=15)
    except (aiohttp.ClientError, asyncio.TimeoutError, ValueError):
        await message.answer("Не удалось получить ответ от Jamendo. Попробуй позже.")
        return

    if not tracks:
        await message.answer("В Jamendo ничего не нашлось. Попробуй другое написание.")
        return

    exact = [
        track for track in tracks
        if key in {
            normalize(track["name"]),
            normalize(label(track)),
            normalize(f"{track['name']} {track['artist_name']}"),
        }
    ]
    if len(exact) == 1:
        await send_track(message, exact[0])
        return

    buttons = [
        [InlineKeyboardButton(
            text=label(track)[:64],
            callback_data=f"jam:{track['id']}",
        )]
        for track in (exact or tracks)[:5]
    ]
    await message.answer(
        "Выбери нужный трек:",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons),
    )


@dp.callback_query(F.data.regexp(r"^jam:[0-9]+$"))
async def choose(callback: CallbackQuery, jamendo: aiohttp.ClientSession, client_id: str):
    await callback.answer()
    if not isinstance(callback.message, Message):
        return

    track_id = callback.data.split(":", 1)[1]
    try:
        tracks = await find_tracks(jamendo, client_id, id=track_id, limit=1)
    except (aiohttp.ClientError, asyncio.TimeoutError, ValueError):
        await callback.message.answer("Не удалось получить трек. Попробуй ещё раз.")
        return

    if tracks:
        await send_track(callback.message, tracks[0])
    else:
        await callback.message.answer("Этот трек больше не доступен.")


async def main():
    token = os.getenv("BOT_TOKEN", "").strip()
    client_id = os.getenv("JAMENDO_CLIENT_ID", "").strip()
    if not token or not client_id:
        raise SystemExit("Не заданы BOT_TOKEN или JAMENDO_CLIENT_ID.")

    timeout = aiohttp.ClientTimeout(total=12)
    async with aiohttp.ClientSession(timeout=timeout) as jamendo:
        async with Bot(token=token) as bot:
            await dp.start_polling(bot, jamendo=jamendo, client_id=client_id)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    asyncio.run(main())
