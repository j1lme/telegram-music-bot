FROM python:3.12-slim

COPY --from=denoland/deno:bin-2.9.8 /deno /usr/local/bin/deno

RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

RUN pip install --no-cache-dir "aiogram>=3.7,<4" ytmusicapi "yt-dlp[default]"

COPY bot.py .
CMD ["python", "-u", "bot.py"]
