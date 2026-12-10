FROM python:3.12-slim
WORKDIR /app

RUN pip install --no-cache-dir "aiogram>=3,<4" "aiohttp>=3,<4"

COPY bot.py ./
CMD ["python", "-u", "bot.py"]
