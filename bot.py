# Telegram music bot
import asyncio
import logging
import os
import re
import secrets
from collections import OrderedDict
from urllib.parse import quote, urlsplit

import aiohttp
from aiogram import Bot, Dispatcher, F
from aiogram.exceptions import TelegramAPIError
from aiogram.filters import CommandStart
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
    URLInputFile,
)

dp = Dispatcher()
ARCHIVE = "https://archive.org"
MAX_FILE_SIZE = 49_000_000
results_cache = OrderedDict()


def first_text(value):
    if isinstance(value, list):
        value = next((item for item in value if isinstance(item, str) and item), "")
    return value.strip() if isinstance(value, str) else ""


def words(text):
    return re.findall(r"[^\W_]+", text.casefold(), flags=re.UNICODE)


def allowed_license(value):
    values = value if isinstance(value, list) else [value]
    for item in values:
        if not isinstance(item, str):
            continue
        link = urlsplit(item.strip())
        if link.scheme not in {"http", "https"}:
            continue
        if link.netloc.lower() not in {"creativecommons.org", "www.creativecommons.org"}:
            continue
        if re.fullmatch(
            r"/(?:publicdomain/zero/1\.0|licenses/by(?:-sa)?/[1-4]\.[05])/?",
            link.path,
        ):
            return "https://creativecommons.org" + link.path
    return None


async def get_json(http, path, params=None):
    async with http.get(ARCHIVE + path, params=params) as response:
        response.raise_for_status()
        return await response.json(content_type=None)


async def get_tracks(http, item_id, terms, gate):
    if not re.fullmatch(r"[A-Za-z0-9._-]+", item_id) or item_id in {".", ".."}:
        return []

    async with gate:
        data = await get_json(http, "/metadata/" + item_id)

    meta = data.get("metadata") or {}
    license_url = allowed_license(meta.get("licenseurl"))
    if not license_url or str(meta.get("access-restricted-item", "")).lower() == "true":
        return []

    title = first_text(meta.get("title")) or item_id
    artist = first_text(meta.get("creator"))
    tracks = {}

    for file in data.get("files", []):
        name = first_text(file.get("name"))
        if not name.lower().endswith(".mp3") or file.get("source") == "metadata":
            continue
        if str(file.get("private", "")).lower() in {"true", "1"}:
            continue

        try:
            size = int(file.get("size", 0))
        except (ValueError, TypeError):
            continue

        if not 0 < size <= MAX_FILE_SIZE:
            continue

        stem = name.rsplit("/", 1)[-1][:-4]
        track_title = first_text(file.get("title")) or stem
        performer = first_text(file.get("artist")) or artist
        track_words = set(words(f"{track_title} {performer} {title} {artist}"))
        key = (track_title.casefold(), performer.casefold())
        track = (
            track_title,
            performer,
            f"{ARCHIVE}/download/{item_id}/{quote(name, safe='')}",
            f"{ARCHIVE}/details/{item_id}",
            license_url,
        )
        score = sum(term in track_words for term in terms)
        original = file.get("source") == "original"
        if key not in tracks or original > tracks[key][1]:
            tracks[key] = (score, original, track)

    return sorted(tracks.values(), key=lambda row: row[0], reverse=True)[:8]


async def search_archive(http, terms):
    clauses = " AND ".join(
        f'(title:"{term}" OR creator:"{term}")' for term in terms
    )
    data = await get_json(
        http,
        "/advancedsearch.php",
        params={
            "q": f"mediatype:audio AND licenseurl:[* TO *] AND ({clauses})",
            "fl[]": "identifier",
            "rows": 24,
            "output": "json",
        },
    )
    docs = data["response"]["docs"]
    ids = [doc["identifier"] for doc in docs if doc.get("identifier")]
    gate = asyncio.Semaphore(6)
    batches = await asyncio.gather(
        *(get_tracks(http, item_id, terms, gate) for item_id in ids),
        return_exceptions=True,
    )

    rows = []
    for batch in batches:
        if isinstance(batch, list):
            rows.extend(batch)
    if ids and not rows and any(isinstance(batch, Exception) for batch in batches):
        raise ValueError("Не удалось прочитать часть записей архива")

    rows.sort(key=lambda row: row[0], reverse=True)
    return [track for _, _, track in rows]


@dp.message(CommandStart())
async def start(message: Message):
    await message.answer(
        "Напиши название песни, имя исполнителя или оба сразу. "
        "Нажми на результат — пришлю полный MP3, если он доступен в архиве."
    )


@dp.message(F.text, ~F.text.startswith("/"))
async def search(message: Message, http: aiohttp.ClientSession):
    terms = words((message.text or "")[:160])[:10]
    if not terms:
        await message.answer("Напиши название песни или имя исполнителя.")
        return

    try:
        tracks = await search_archive(http, terms)
    except (aiohttp.ClientError, asyncio.TimeoutError, ValueError, KeyError):
        await message.answer("Не удалось получить результаты из архива. Попробуй ещё раз.")
        return

    buttons = []
    seen = set()
    for track in tracks:
        title, artist = track[:2]
        key = (title.casefold(), artist.casefold())
        if key in seen:
            continue
        seen.add(key)
        result_id = secrets.token_hex(8)
        results_cache[result_id] = (message.chat.id, track)
        while len(results_cache) > 1000:
            results_cache.popitem(last=False)

        label = f"{artist} — {title}" if artist else title
        buttons.append([
            InlineKeyboardButton(text=label[:65], callback_data=f"mp3:{result_id}")
        ])
        if len(buttons) == 8:
            break

    if not buttons:
        await message.answer(
            "В архиве не нашлось доступного MP3 по этому запросу. "
            "Попробуй другое написание или введи только имя исполнителя."
        )
        return

    await message.answer(
        "Выбери трек — пришлю его файлом:",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons),
    )


@dp.callback_query(F.data.regexp(r"^mp3:[0-9a-f]{16}$"))
async def send_track(callback: CallbackQuery):
    if not isinstance(callback.message, Message):
        await callback.answer("Этот список недоступен.", show_alert=True)
        return

    result_id = callback.data.split(":", 1)[1]
    cached = results_cache.get(result_id)
    if not cached or cached[0] != callback.message.chat.id:
        await callback.answer("Список устарел. Поищи трек заново.", show_alert=True)
        return

    await callback.answer("Загружаю MP3…")
    title, artist, download, source, license_url = cached[1]
    try:
        await callback.message.answer_audio(
            audio=URLInputFile(download, filename="track.mp3", timeout=120),
            title=title[:64],
            performer=artist[:64] or None,
            caption=f"Источник: {source}\nЛицензия: {license_url}",
        )
    except (TelegramAPIError, aiohttp.ClientError, asyncio.TimeoutError):
        await callback.message.answer(
            "Не удалось отправить MP3. Попробуй ещё раз или выбери другой трек."
        )


async def main():
    token = os.getenv("BOT_TOKEN", "").strip()
    if not token:
        raise SystemExit("В Railway не задан BOT_TOKEN.")

    async with aiohttp.ClientSession(
        timeout=aiohttp.ClientTimeout(total=15)
    ) as http:
        async with Bot(token=token) as bot:
            await dp.start_polling(bot, http=http)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    asyncio.run(main())
