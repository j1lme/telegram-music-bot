FROM python:3.12-slim

RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

RUN pip install --no-cache-dir "aiogram>=3.7,<4" ytmusicapi pytubefix

COPY bot.py .
CMD ["python", "-u", "bot.py"]
