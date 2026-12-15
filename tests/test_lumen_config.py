"""lumen/config.py: import-time environment parsing, secret derivation and the production guard."""
import importlib
import logging
import os
import pathlib

import pytest

from lumen import config as lumen_config

# Everything the module reads at import; a test starts from none of them.
_ENV_NAMES = (
    "BOT_TOKEN", "TELEGRAM_TOKEN", "TELEGRAM_BOT_TOKEN", "GEMINI_API_KEY", "ADMIN_SECRET_SEED",
    "OWNER_ID", "BOT_OWNER_ID", "ADMIN_ID", "TELEGRAM_OWNER_ID", "SPACE_ID", "SPACE_HOST",
    "UPSTASH_REDIS_REST_URL", "UPSTASH_REDIS_REST_TOKEN", "LUMEN_PROXY_SECRET",
    "MUNITO_API_KEY", "MUNITO_BASE_URL",
)


@pytest.fixture
def config_env(monkeypatch):
    """A controlled environment to re-import lumen.config in. `.env` reads stay closed for the
    whole fixture, the restore reload included: a checkout with a real .env must not feed a
    live key into the module."""
    real_exists = pathlib.Path.exists
    pathlib.Path.exists = lambda self: False if self.name == ".env" else real_exists(self)
    for name in _ENV_NAMES:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("BOT_TOKEN", "test-token-not-real")
    try:
        yield importlib.reload
    finally:
        monkeypatch.undo()
        importlib.reload(lumen_config)
        pathlib.Path.exists = real_exists


def test_owner_id_first_valid_variable_wins(config_env, monkeypatch):
    monkeypatch.setenv("OWNER_ID", " 4242 ")
    monkeypatch.setenv("BOT_OWNER_ID", "7")
    config_env(lumen_config)
    assert lumen_config.OWNER_ID == 4242


@pytest.mark.parametrize("alias", ["BOT_OWNER_ID", "ADMIN_ID", "TELEGRAM_OWNER_ID"])
def test_owner_id_falls_back_to_aliases(config_env, monkeypatch, alias):
    monkeypatch.setenv(alias, "777")
    config_env(lumen_config)
    assert lumen_config.OWNER_ID == 777


@pytest.mark.parametrize("garbage", ["²", "abc", "12 34", "1.5", "+7", "٤٢"])
def test_owner_id_typo_neither_crashes_the_import_nor_logs_the_value(config_env, monkeypatch, caplog, garbage):
    # str.isdigit() accepts "²": int() then raised a bare ValueError at import and took the
    # process down before a usable alias was even looked at.
    monkeypatch.setenv("OWNER_ID", garbage)
    monkeypatch.setenv("BOT_OWNER_ID", "4242")
    with caplog.at_level(logging.WARNING, logger="bot"):
        config_env(lumen_config)
    assert lumen_config.OWNER_ID == 4242
    assert "OWNER_ID is not a numeric Telegram user id" in caplog.text
    assert garbage not in caplog.text


def test_owner_id_garbage_alone_leaves_no_owner(config_env, monkeypatch):
    monkeypatch.setenv("OWNER_ID", "twelve")
    config_env(lumen_config)
    assert lumen_config.OWNER_ID is None


def test_production_requires_admin_secret_seed(config_env, monkeypatch):
    # Without the seed the admin keys would derive from BOT_TOKEN: a token leak would then
    # expose every chat history and allow forged updates.
    monkeypatch.setenv("SPACE_ID", "some-space")
    with pytest.raises(RuntimeError, match="ADMIN_SECRET_SEED is required in production"):
        config_env(lumen_config)
    monkeypatch.setenv("ADMIN_SECRET_SEED", "independent-seed")
    config_env(lumen_config)
    assert lumen_config.WEBHOOK_SECRET and lumen_config.ADMIN_PANEL_KEY


def test_admin_keys_derive_from_seed_not_from_token(config_env, monkeypatch):
    monkeypatch.setenv("ADMIN_SECRET_SEED", "first-seed")
    config_env(lumen_config)
    first = (lumen_config.WEBHOOK_SECRET, lumen_config.ADMIN_PANEL_KEY)
    assert len(first[0]) == 32 and len(first[1]) == 24
    assert first[0] != first[1]

    monkeypatch.setenv("BOT_TOKEN", "rotated-token")
    config_env(lumen_config)
    assert (lumen_config.WEBHOOK_SECRET, lumen_config.ADMIN_PANEL_KEY) == first

    monkeypatch.setenv("ADMIN_SECRET_SEED", "second-seed")
    config_env(lumen_config)
    assert lumen_config.WEBHOOK_SECRET != first[0]
    assert lumen_config.ADMIN_PANEL_KEY != first[1]


def test_token_variable_fallbacks_in_documented_order(config_env, monkeypatch):
    monkeypatch.delenv("BOT_TOKEN")
    config_env(lumen_config)
    assert lumen_config.BOT_TOKEN == ""

    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "third")
    monkeypatch.setenv("TELEGRAM_TOKEN", " second ")
    config_env(lumen_config)
    assert lumen_config.BOT_TOKEN == "second"

    monkeypatch.delenv("TELEGRAM_TOKEN")
    config_env(lumen_config)
    assert lumen_config.BOT_TOKEN == "third"


def test_upstash_needs_both_url_and_token(config_env, monkeypatch, caplog):
    monkeypatch.setenv("UPSTASH_REDIS_REST_URL", "https://example.upstash.io/")
    monkeypatch.setenv("UPSTASH_REDIS_REST_TOKEN", "token")
    config_env(lumen_config)
    assert lumen_config.USE_UPSTASH is True
    assert lumen_config.UPSTASH_REDIS_REST_URL == "https://example.upstash.io"

    monkeypatch.delenv("UPSTASH_REDIS_REST_TOKEN")
    with caplog.at_level(logging.WARNING, logger="bot"):
        config_env(lumen_config)
    assert lumen_config.USE_UPSTASH is False
    assert "UPSTASH_REDIS_REST_URL/UPSTASH_REDIS_REST_TOKEN" in caplog.text


def test_munito_base_url_default_and_trailing_slash(config_env, monkeypatch):
    config_env(lumen_config)
    assert lumen_config.MUNITO_BASE_URL == "https://api.munito.ai/inference/v1"

    monkeypatch.setenv("MUNITO_BASE_URL", " https://api.eu.munito.ai/inference/v1/ ")
    config_env(lumen_config)
    assert lumen_config.MUNITO_BASE_URL == "https://api.eu.munito.ai/inference/v1"


def test_load_env_file_parses_quotes_exports_and_keeps_environment_first(tmp_path, monkeypatch):
    monkeypatch.setenv("LUMEN_TEST_PRESENT", "from-environment")
    (tmp_path / ".env").write_text("\n".join([
        "# comment",
        "export LUMEN_TEST_VALUE=\"quoted value\"",
        "LUMEN_TEST_TAB='a\\tb'",
        "LUMEN_TEST_PRESENT=from-file",
        "MALFORMED_LINE_WITHOUT_EQUALS",
        "=no-name",
    ]), encoding="utf-8")
    lumen_config._load_env_file(tmp_path / ".env")
    assert os.environ["LUMEN_TEST_VALUE"] == "quoted value"
    assert os.environ["LUMEN_TEST_TAB"] == "a\tb"
    # A variable already set in the real environment is never overwritten by the file.
    assert os.environ["LUMEN_TEST_PRESENT"] == "from-environment"
    for name in ("LUMEN_TEST_VALUE", "LUMEN_TEST_TAB"):
        monkeypatch.delenv(name)


def test_load_env_file_missing_or_unreadable_never_raises(tmp_path, caplog):
    lumen_config._load_env_file(tmp_path / "missing.env")

    broken = tmp_path / "broken.env"
    broken.mkdir()  # read_text on a directory raises, as a locked or truncated file would
    with caplog.at_level(logging.WARNING, logger="bot"):
        lumen_config._load_env_file(broken)
    assert "Failed to parse .env file" in caplog.text


def test_every_secret_variable_is_registered_for_redaction():
    # _SECRET_NAMES feeds log masking and the Sentry scrub; an unregistered key is printed as is.
    for name in ("BOT_TOKEN", "GEMINI_API_KEY", "MUNITO_API_KEY", "ADMIN_SECRET_SEED", "WEBHOOK_SECRET",
                 "ADMIN_PANEL_KEY", "LUMEN_PROXY_SECRET", "UPSTASH_REDIS_REST_TOKEN", "SENTRY_DSN",
                 "TAVILY_API_KEY", "CLOUDFLARE_API_TOKEN", "DEV_TRACE_SALT"):
        assert name in lumen_config._SECRET_NAMES, name
