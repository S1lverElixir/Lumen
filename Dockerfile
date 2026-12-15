# UPDATED (dependency audit, August 16, 2026): 8.1.2 -> 9.0 — a major
# upstream FFmpeg bump (ABI break inside libraries, but not in the CLI flags the
# bot actually uses: -c:a libopus/-vf scale/ffprobe -show_entries — none
# of them are touched by the 9.0 release notes, see the official Changelog). Verified
# selectively before the bump, not blindly.
FROM mwader/static-ffmpeg:9.0 AS ffmpeg

# UPDATED (dependency audit, August 16, 2026): 3.10 -> 3.13 — requirements.txt
# already required only "Python 3.10+" (not specifically 3.10), and all pinned
# dependency versions (aiogram 3.31, google-genai 2.24, fastapi 0.141, uvicorn
# 0.53, etc.) declare support up to 3.14 — a full run of the test suite
# under the new version passed without a single code change.
FROM python:3.13-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app

# ca-certificates is needed for TLS from Python (Gemini API, Munito, Pollinations, TikWM,
# Deno proxy, etc.). apt-get install ffmpeg was removed from here — see below.
RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates \
    && rm -rf /var/lib/apt/lists/*

# ffmpeg/ffprobe are static binaries from a separate minimal image, not from apt.
# The ffmpeg package in Debian trixie (the current python:3.13-slim base layer) pulls in ~205
# transitive dependencies — X11, Vulkan, Mesa OpenGL, PulseAudio, JACK, libsdl2,
# Samba/Kerberos, fonts, etc. (a GUI/audio-server stack needed only for ffplay,
# which the project does not use at all). That is ~460 MB of extra image size and noticeably
# longer and "heavy" build — while the bot only needs the ffmpeg/ffprobe binaries themselves
# for headless tasks (converting audio to OGG/Opus for /tts, extracting previews and
# video metadata for TikTok). Static binaries have no external dependencies
# at all — they are simply copied into PATH.
COPY --from=ffmpeg /ffmpeg /usr/local/bin/ffmpeg
COPY --from=ffmpeg /ffprobe /usr/local/bin/ffprobe

# No `pip install --upgrade pip`: the tool versions are not pinned, and the image
# is rebuilt from scratch on every deploy — such a step makes the build non-reproducible
# in exactly the sense that requirements.txt is pinned for (audit 26.09.2026).
COPY requirements.txt /app/requirements.txt
RUN pip install -r /app/requirements.txt

COPY . /app

# Unprivileged user: the bot writes only inside /app (bot.log and
# the local state fallback) and to ffmpeg temp files, so we hand the directory
# over to it before switching USER (owner's decision 16.11.2026).
RUN useradd --create-home --uid 10001 app \
    && chown -R app:app /app
USER app

EXPOSE 7860

# A cheap liveness probe — in-memory "/" with no network calls (see healthcheck in
# lumen/admin.py). There is no separate curl in the image — stdlib-urllib is enough.
HEALTHCHECK --interval=60s --timeout=5s --start-period=60s --retries=3 \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:7860/', timeout=4)"

CMD ["python", "-u", "bot.py"]
