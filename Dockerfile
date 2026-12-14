# ОБНОВЛЕНО (аудит зависимостей, 16 августа 2026): 8.1.2 -> 9.0 — мажорный
# апстрим-бамп FFmpeg (ABI-слом внутри библиотек, но не в CLI-флагах, которые
# реально использует бот: -c:a libopus/-vf scale/ffprobe -show_entries — ни один
# из них не тронут релиз-нотами 9.0, см. официальный Changelog). Проверено
# точечно перед бампом, а не вслепую.
FROM mwader/static-ffmpeg:9.0 AS ffmpeg

# ОБНОВЛЕНО (аудит зависимостей, 16 августа 2026): 3.10 -> 3.13 — requirements.txt
# и так уже требовали только "Python 3.10+" (не конкретно 3.10), все закреплённые
# версии зависимостей (aiogram 3.31, google-genai 2.24, fastapi 0.141, uvicorn
# 0.53 и т.д.) заявляют поддержку вплоть до 3.14 — полный прогон тестового сьюта
# под новой версией прошёл без единого изменения кода.
FROM python:3.13-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app

# ca-certificates нужен для TLS из Python (Gemini API, Munito, Pollinations, TikWM,
# Deno-прокси и т.д.). apt-get install ffmpeg отсюда убран — см. ниже.
RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates \
    && rm -rf /var/lib/apt/lists/*

# ffmpeg/ffprobe — статические бинарники из отдельного минимального образа, а не из apt.
# Пакет ffmpeg в Debian trixie (текущий базовый слой python:3.13-slim) тянет ~205
# транзитивных зависимостей — X11, Vulkan, Mesa OpenGL, PulseAudio, JACK, libsdl2,
# Samba/Kerberos, шрифты и т.п. (GUI/аудиосервер-стек, нужный только для ffplay,
# который в проекте не используется вообще). Это лишние ~460 МБ в образе и заметно
# более долгая и "тяжёлая" сборка — а боту нужны только сами бинарники ffmpeg/ffprobe
# для headless-задач (конвертация аудио в OGG/Opus для /tts, извлечение превью и
# метаданных видео для TikTok). Статические бинарники не имеют внешних зависимостей
# вообще — они просто копируются в PATH.
COPY --from=ffmpeg /ffmpeg /usr/local/bin/ffmpeg
COPY --from=ffmpeg /ffprobe /usr/local/bin/ffprobe

# Без `pip install --upgrade pip`: версии инструмента не зафиксированы, а образ
# пересобирается с нуля на каждом деплое — такой шаг делает сборку невоспроизводимой
# ровно в том смысле, ради которого закреплён requirements.txt (аудит 26.09.2026).
COPY requirements.txt /app/requirements.txt
RUN pip install -r /app/requirements.txt

COPY . /app

# Непривилегированный пользователь: бот пишет только внутри /app (bot.log и
# локальный фолбэк состояния) и во временные файлы ffmpeg, поэтому каталог
# отдаём ему до переключения USER (решение владельца 16.11.2026).
RUN useradd --create-home --uid 10001 app \
    && chown -R app:app /app
USER app

EXPOSE 7860

# Дешёвая проба живости — in-memory "/" без сетевых вызовов (см. healthcheck в
# lumen/admin.py). Отдельного curl в образе нет — хватает stdlib-urllib.
HEALTHCHECK --interval=60s --timeout=5s --start-period=60s --retries=3 \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:7860/', timeout=4)"

CMD ["python", "-u", "bot.py"]
