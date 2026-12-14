"""Local .env loading and import-time token/owner selection."""

import logging
import os
import subprocess
import sys
from pathlib import Path

import pytest

from lumen import config as lumen_config


ROOT = Path(__file__).resolve().parents[1]


def test_load_env_file_parses_lines_and_respects_existing_environment(monkeypatch, tmp_path, caplog):
    env_file = tmp_path / ".env"
    env_file.write_text(
        "# comment\n"
        "\n"
        "BROKEN LINE WITHOUT EQUALS\n"
        "=empty key\n"
        " export EXPORTED = 'exported value' \n"
        'QUOTED="quoted value"\n'
        "ESCAPED=line1\\nline2\\tend\n"
        "EXISTING=from file\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("EXISTING", "from environment")
    for name in ("EXPORTED", "QUOTED", "ESCAPED"):
        monkeypatch.delenv(name, raising=False)

    lumen_config._load_env_file(env_file)

    assert os.environ["EXPORTED"] == "exported value"
    assert os.environ["QUOTED"] == "quoted value"
    assert os.environ["ESCAPED"] == "line1\nline2\tend"
    assert os.environ["EXISTING"] == "from environment"


def test_load_env_file_missing_file_is_noop(monkeypatch, tmp_path):
    monkeypatch.delenv("MISSING_FILE_KEY", raising=False)
    lumen_config._load_env_file(tmp_path / "absent.env")
    assert "MISSING_FILE_KEY" not in os.environ


def test_load_env_file_logs_parse_failure_without_secret_value(monkeypatch, tmp_path, caplog):
    bad_path = tmp_path / "broken.env"
    bad_path.write_bytes(b"\xffSECRET_TOKEN=super-secret-value\n")
    monkeypatch.delenv("SECRET_TOKEN", raising=False)
    with caplog.at_level(logging.WARNING, logger="bot"):
        lumen_config._load_env_file(bad_path)
    assert "Failed to parse .env file" in caplog.text
    assert "super-secret-value" not in caplog.text
    assert "SECRET_TOKEN" not in os.environ


def _run_config_probe(tmp_path, env_overrides, expected):
    env = dict(os.environ)
    env.update({
        "PYTHONPATH": str(ROOT),
        "PYTHONDONTWRITEBYTECODE": "1",
        "EXPECTED_TOKEN": expected[0],
        "EXPECTED_OWNER": "" if expected[1] is None else str(expected[1]),
    })
    for key in (
        "BOT_TOKEN", "TELEGRAM_TOKEN", "TELEGRAM_BOT_TOKEN", "OWNER_ID",
        "BOT_OWNER_ID", "ADMIN_ID", "TELEGRAM_OWNER_ID", "SPACE_ID", "SPACE_HOST",
        "ADMIN_SECRET_SEED", "UPSTASH_REDIS_REST_URL", "UPSTASH_REDIS_REST_TOKEN",
    ):
        env.pop(key, None)
    env.update(env_overrides)
    script = (
        "import os, pathlib\n"
        "_real_exists = pathlib.Path.exists\n"
        "pathlib.Path.exists = lambda self, *a, **k: False if self.name == '.env' else _real_exists(self, *a, **k)\n"
        "import lumen.config as c\n"
        "expected_owner = int(os.environ['EXPECTED_OWNER']) if os.environ['EXPECTED_OWNER'] else None\n"
        "assert c.BOT_TOKEN == os.environ['EXPECTED_TOKEN']\n"
        "assert c.OWNER_ID == expected_owner\n"
        "print('OK')\n"
    )
    return subprocess.run(
        [sys.executable, "-c", script], cwd=tmp_path, env=env,
        capture_output=True, text=True, timeout=30,
    )


@pytest.mark.parametrize(("overrides", "expected"), [
    ({"BOT_TOKEN": "primary", "TELEGRAM_TOKEN": "fallback", "OWNER_ID": "10", "BOT_OWNER_ID": "20"}, ("primary", 10)),
    ({"TELEGRAM_TOKEN": "fallback", "OWNER_ID": "bad", "ADMIN_ID": "30"}, ("fallback", 30)),
    ({"TELEGRAM_BOT_TOKEN": "last", "TELEGRAM_OWNER_ID": "40"}, ("last", 40)),
    ({}, ("", None)),
])
def test_config_import_token_and_owner_fallbacks(tmp_path, overrides, expected):
    result = _run_config_probe(tmp_path, overrides, expected)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "OK"


def test_config_import_refuses_production_without_independent_admin_seed(tmp_path):
    result = _run_config_probe(tmp_path, {"BOT_TOKEN": "token", "SPACE_ID": "space"}, ("token", None))
    assert result.returncode != 0
    assert "ADMIN_SECRET_SEED is required in production" in result.stderr
