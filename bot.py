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
BOT_TAG = "@j1lmemusik_bot"
MAX_FILE_SIZE = 49_000_000
MAX_RESULTS = 8
MAX_CACHE = 1000

results_cache = OrderedDict()


def first_text(value):
    if isinstance(value, list):
        return next(
            (item.strip() for item in value if isinstance(item, str) and item.strip()),
            "",
        )
    return value.strip() if isinstance(value, str) else ""


def words(text):
    return re.findall(r"[^\W_]+", text.casefold())


def allowed_license(value):
    values = value if isinstance(value, list) else [value]
    for item in values:
        if not isinstance(item, str):
            continue

        try:
            link = urlsplit(item.strip())
        except ValueError:
            continue

        if link.scheme not in {"http", "https"}:
            continue
        if link.netloc.lower() not in {
            "creativecommons.org",
            "www.creativecommons.org",
        }:
            continue

        path = link.path.rstrip("/")
        if re.fullmatch(
            r"/(?:publicdomain/zero/1\.0|licenses/by(?:-sa)?/(?:1\.0|2\.0|2\.5|3\.0|4\.0))",
            path,
        ):
            return f"https://creativecommons.org{path}/"

    return None


async def get_json(http, path, params=None):
    async with http.get(ARCHIVE + path, params=params) as response:
        response.raise_for_status()
        return await response.json(content_type=None)


async def get_tracks(http, item_id, terms, gate):
    if not re.fullmatch(r"[A-Za-z0-9._-]+", item_id) or item_id in {".", ".."}:
        return []

    async with gate:
        data = await get_json(http, f"/metadata/{item_id}")

    meta = data.get("metadata") or {}
    license_url = allowed_license(meta.get("licenseurl"))
    if not license_url:
        return []
    if str(meta.get("access-restricted-item", "")).lower() in {"true", "1"}:
        return []

    item_title = first_text(meta.get("title")) or item_id
    creator = first_text(meta.get("creator"))
    item_words = set(words(f"{item_title} {creator}"))
    tracks = {}

    for file in data.get("files") or []:
        name = first_text(file.get("name"))
        if not name.lower().endswith(".mp3") or file.get("source") == "metadata":
            continue
        if str(file.get("private", "")).lower() in {"true", "1"}:
            continue

        parts = name.split("/")
        if any(part in {"", ".", ".."} for part in parts):
            continue

        try:
            size = int(file.get("size", 0))
        except (ValueError, TypeError):
            continue
        if not 0 < size <= MAX_FILE_SIZE:
            continue

        title = first_text(file.get("title")) or parts[-1][:-4]
        artist = first_text(file.get("artist")) or creator
        track_words = set(words(f"{title} {artist} {parts[-1][:-4]}"))

        if not terms.issubset(track_words | item_words):
            continue

        score = len(terms & track_words)
        original = file.get("source") == "original"
        path = "/".join(quote(part, safe="") for part in parts)
        track = (
            title,
            artist,
            creator,
            f"{ARCHIVE}/download/{item_id}/{path}",
            f"{ARCHIVE}/details/{item_id}",
            license_url,
        )

        key = (title.casefold(), artist.casefold())
        previous = tracks.get(key)
        if previous is None or (score, original) > previous[:2]:
            tracks[key] = (score, original, track)

    return sorted(
        tracks.values(), key=lambda row: row[:2], reverse=True
    )[:MAX_RESULTS]


async def search_archive(http, terms, gate):
    clauses = " AND ".join(
        f'(title:"{term}" OR creator:"{term}" '
        f'OR description:"{term}" OR subject:"{term}")'
        for term in terms
    )
    data = await get_json(
        http,
        "/advancedsearch.php",
        params={
            "q": f"mediatype:audio AND licenseurl:[* TO *] AND ({clauses})",
            "fl[]": "identifier",
            "rows": 40,
            "output": "json",
        },
    )

    docs = data["response"]["docs"]
    ids = list(dict.fromkeys(
        doc["identifier"]
        for doc in docs
        if isinstance(doc.get("identifier"), str)
    ))
    batches = await asyncio.gather(
        *(get_tracks(http, item_id, set(terms), gate) for item_id in ids),
        return_exceptions=True,
    )

    rows = []
    had_error = False
    for batch in batches:
        if isinstance(batch, list):
            rows.extend(batch)
        elif isinstance(batch, Exception):
            had_error = True

    if not rows and had_error:
        raise ValueError("Не удалось прочитать часть записей архива.")

    rows.sort(key=lambda row: row[:2], reverse=True)
    return [track for _, _, track in rows]


@dp.message(CommandStart())
async def start(message: Message):
    await message.answer(
        "Вась, напиши название песни. "
        "Выбери трек из списка."
    )


@dp.message(F.text, ~F.text.startswith("/"))
async def search(
    message: Message,
    http: aiohttp.ClientSession,
    archive_gate: asyncio.Semaphore,
):
    terms = words((message.text or "")[:160])[:10]
    terms = [term for term in terms if term not in {"и", "and"}] or terms
    terms = list(dict.fromkeys(terms))

    if not terms:
        await message.answer("Напиши название песни или имя исполнителя.")
        return

    try:
        tracks = await search_archive(http, terms, archive_gate)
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
        while len(results_cache) > MAX_CACHE:
            results_cache.popitem(last=False)

        label = f"{artist} — {title}" if artist else title
        buttons.append([
            InlineKeyboardButton(text=label[:65], callback_data=f"mp3:{result_id}")
        ])
        if len(buttons) == MAX_RESULTS:
            break

    if not buttons:
        await message.answer(
            "Доступный MP3 не нашёлся. Попробуй только название трека "
            "или другое написание имени исполнителя."
        )
        return

    await message.answer(
        "Выбери трек — пришлю его файлом:",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons),
    )


@dp.callback_query(F.data.regexp(r"^mp3:[0-9a-f]{16}$"))
async def send_track(callback: CallbackQuery):
    message = callback.message
    if not isinstance(message, Message) or not callback.data:
        await callback.answer("Этот список недоступен.", show_alert=True)
        return

    result_id = callback.data.split(":", 1)[1]
    cached = results_cache.get(result_id)
    if not cached or cached[0] != message.chat.id:
        await callback.answer("Список устарел. Поищи трек заново.", show_alert=True)
        return

    await callback.answer("Загружаю MP3…")
    title, artist, creator, download, source, license_url = cached[1]

    caption = BOT_TAG
    if "/licenses/" in license_url:
        credit = " / ".join(dict.fromkeys(name for name in (artist, creator) if name))
        if credit:
            caption += f"\nАвтор / исполнитель: {credit[:240]}"
        caption += f"\nИсточник: {source}\nЛицензия: {license_url}"

    try:
        await message.answer_audio(
            audio=URLInputFile(download, filename="track.mp3", timeout=120),
            title=title[:64],
            performer=artist[:64] or None,
            caption=caption,
        )
    except (TelegramAPIError, aiohttp.ClientError, asyncio.TimeoutError):
        await message.answer("Не удалось отправить MP3. Попробуй ещё раз или выбери другой трек.")


async def main():
    token = os.getenv("BOT_TOKEN", "").strip()
    if not token:
        raise SystemExit("В Railway не задана переменная BOT_TOKEN.")

    timeout = aiohttp.ClientTimeout(total=25)
    async with aiohttp.ClientSession(timeout=timeout) as http:
        async with Bot(token=token) as bot:
            await dp.start_polling(
                bot,
                http=http,
                archive_gate=asyncio.Semaphore(6),
            )


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    asyncio.run(main())
