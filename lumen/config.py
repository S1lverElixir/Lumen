"""Provider tokens, owner id, webhook/admin secrets, and the secret-name registry."""

import hashlib
import logging
import os
import secrets
from pathlib import Path

_log = logging.getLogger("bot")

_SECRET_NAMES = (
    "BOT_TOKEN", "TELEGRAM_TOKEN", "TELEGRAM_BOT_TOKEN", "GEMINI_API_KEY",
    "GROQ_API_KEY", "ADMIN_SECRET_SEED",
    "MUNITO_API_KEY",
    "_ADMIN_SECRET_SEED", "WEBHOOK_SECRET", "ADMIN_PANEL_KEY",
    "UPSTASH_REDIS_REST_TOKEN", "LUMEN_PROXY_SECRET", "CLOUDFLARE_API_TOKEN",
    # Read from the environment and go into headers/URLs, but they were missing here — AGENTS.md
    # requires every secret variable to be registered (review 30.11.2026).
    "TAVILY_API_KEY", "BRAVE_API_KEY", "EXA_API_KEY", "YOUTUBE_API_KEY",
    "DEV_TRACE_SALT",
    "UPSTASH_REDIS_REST_URL", "SENTRY_DSN",
)
# The threshold cuts off only very short values: a one-character token ate regular
# letters in diagnostics ("token" → "t<REDACTED>en"). At 8 it extended to real
# keys too, and a short secret was not masked anywhere — neither in /logs nor Sentry, even though
# the variable is registered in _SECRET_NAMES (review 30.11.2026, round 10).
_MIN_SECRET_LEN = 4

def _load_env_file(path: Path) -> None:
    if not path.exists():
        return
    try:
        # utf-8-sig: a BOM from a Windows editor would otherwise become part of the
        # first variable's name, so that variable silently did not load.
        for raw_line in path.read_text(encoding="utf-8-sig").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#"):
                continue
            if line.startswith("export "):
                line = line[7:].strip()
            if "=" not in line:
                continue
            key, value = line.split("=", 1)
            key = key.strip()
            value = value.strip()
            if not key or key in os.environ:
                continue
            if (value.startswith('"') and value.endswith('"')) or (value.startswith("'") and value.endswith("'")):
                value = value[1:-1]
            value = value.replace('\\n', '\n').replace('\\t', '\t')
            os.environ[key] = value
    except Exception as exc:
        _log.warning("[setup] Failed to parse .env file %s (%s)", path, type(exc).__name__)

for _env_path in (Path('/app/.env'), Path('.env')):
    _load_env_file(_env_path)
BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
if not BOT_TOKEN:
    BOT_TOKEN = os.getenv("TELEGRAM_TOKEN", "").strip()
if not BOT_TOKEN:
    BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()

if not BOT_TOKEN:
    _log.warning("[setup] BOT_TOKEN is empty! Please verify BOT_TOKEN/TELEGRAM_BOT_TOKEN environment variables in settings or .env.")
else:
    _log.info("[setup] BOT_TOKEN configured successfully (length: %d)", len(BOT_TOKEN))
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "").strip()
# Groq is only for Whisper voice transcription (_transcribe_audio); Groq chat models were removed from the code on 05.11.2026.
GROQ_API_KEY = os.getenv("GROQ_API_KEY", "").strip()
GROQ_BASE_URL = "https://api.groq.com/openai/v1"
# Munito AI — the primary text and vision provider since 05.11.2026 (measured by eval/munito_probe.py):
# zero retention by default, and training on prompts is prohibited. With no key, the route
# pretends the provider does not exist and answers only with Gemini.
MUNITO_API_KEY = os.getenv("MUNITO_API_KEY", "").strip()
MUNITO_BASE_URL = (os.getenv("MUNITO_BASE_URL", "").strip() or "https://api.munito.ai/inference/v1").rstrip("/")
OWNER_ID: int | None = None
for env_name in ("OWNER_ID", "BOT_OWNER_ID", "ADMIN_ID", "TELEGRAM_OWNER_ID"):
    val = os.getenv(env_name, "").strip()
    # str.isdigit() accepts digit-like characters such as "²" that int() rejects: one typo in
    # the variable crashed the whole import. The value itself is never logged.
    if not val:
        continue
    if val.isascii() and val.isdigit():
        try:
            OWNER_ID = int(val)
        except ValueError:
            _log.warning("[setup] %s is not a numeric Telegram user id — ignoring it.", env_name)
            continue
        break
    _log.warning("[setup] %s is not a numeric Telegram user id — ignoring it.", env_name)
# ADMIN_SECRET_SEED — an independent salt for secrets (otherwise everything was derived from BOT_TOKEN and rotated only with it). An empty seed with an empty token means a random process secret, not a hardcoded string.
_ADMIN_SECRET_SEED_ENV = os.getenv("ADMIN_SECRET_SEED", "").strip()
if not _ADMIN_SECRET_SEED_ENV and BOT_TOKEN and (os.getenv("SPACE_ID") or os.getenv("SPACE_HOST")):
    # Weak fallback is forbidden in production: otherwise a token leak leads to /export_state
    # and update forgery. The seed is set on HF Space; losing configuration should
    # crash startup rather than silently weaken the admin panel (28.10.2026 audit).
    raise RuntimeError(
        "ADMIN_SECRET_SEED is required in production (HF Space): without it "
        "WEBHOOK_SECRET/ADMIN_PANEL_KEY are derived from BOT_TOKEN."
    )
_ADMIN_SECRET_SEED = _ADMIN_SECRET_SEED_ENV or BOT_TOKEN or secrets.token_hex(32)
if not _ADMIN_SECRET_SEED_ENV and BOT_TOKEN:
    # This is not a failure, but a loud warning in local development: the keys
    # are derived from the bot token, so a token leak means exposure of all chats
    # and forged updates (audit 26.09.2026).
    _log.warning(
        "[setup] ADMIN_SECRET_SEED is not set — WEBHOOK_SECRET/ADMIN_PANEL_KEY are derived from BOT_TOKEN. "
        "A leaked bot token then exposes /export_state and /webhook. Set ADMIN_SECRET_SEED as an HF Space secret.",
    )
WEBHOOK_SECRET = hashlib.sha256(_ADMIN_SECRET_SEED.encode()).hexdigest()[:32]
ADMIN_PANEL_KEY = hashlib.sha256(_ADMIN_SECRET_SEED.encode() + b"admin_panel").hexdigest()[:24]

# Relay shared secret (B2.2a from bot.py).
LUMEN_PROXY_SECRET = os.getenv("LUMEN_PROXY_SECRET", "")

# Upstash backend (B2.2b from bot.py).
UPSTASH_REDIS_REST_URL = os.getenv("UPSTASH_REDIS_REST_URL", "").strip().rstrip("/")
UPSTASH_REDIS_REST_TOKEN = os.getenv("UPSTASH_REDIS_REST_TOKEN", "").strip()
USE_UPSTASH = bool(UPSTASH_REDIS_REST_URL and UPSTASH_REDIS_REST_TOKEN)
if bool(UPSTASH_REDIS_REST_URL) != bool(UPSTASH_REDIS_REST_TOKEN):
    _log.warning('[setup] Only one of UPSTASH_REDIS_REST_URL/UPSTASH_REDIS_REST_TOKEN is set — both are required together, Upstash will not be used.')
