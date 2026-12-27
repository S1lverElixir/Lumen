"""Environment paths, casual-corpus metadata and error exit codes for persona evaluation."""

import argparse
import json
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent


def _load_persona(monkeypatch):
    monkeypatch.syspath_prepend(str(REPO / "eval"))
    import persona_models
    return persona_models


def test_persona_env_paths_are_worktree_or_explicit(monkeypatch, tmp_path):
    # A personal absolute path is not a hidden fallback.
    persona_models = _load_persona(monkeypatch)
    repo = tmp_path / "worktree"
    monkeypatch.setattr(persona_models, "REPO", repo)
    monkeypatch.delenv("LUMEN_ENV_DIR", raising=False)
    assert persona_models.env_files() == [repo / ".env"]
    external = tmp_path / "external"
    monkeypatch.setenv("LUMEN_ENV_DIR", str(external))
    assert persona_models.env_files() == [repo / ".env", external / ".env"]
    monkeypatch.setenv("LUMEN_ENV_DIR", str(repo))
    assert persona_models.env_files() == [repo / ".env"]


def test_persona_missing_explicit_env_dir_is_ignored_without_reading_values(monkeypatch, tmp_path):
    persona_models = _load_persona(monkeypatch)
    monkeypatch.setattr(persona_models, "REPO", tmp_path / "missing-worktree")
    monkeypatch.setenv("LUMEN_ENV_DIR", str(tmp_path / "missing-external"))

    def unexpected_read(*args, **kwargs):
        raise AssertionError("a nonexistent .env must not be read")

    monkeypatch.setattr(Path, "read_text", unexpected_read)
    persona_models.load_env()


def test_casual_questions_have_russian_language_metadata(monkeypatch):
    # Unknown language metadata must not turn a Russian answer into an error.
    persona_models = _load_persona(monkeypatch)
    data = persona_models.load_questions(REPO / "eval" / "persona_questions_casual.json")
    assert data["questions"]
    for question in data["questions"]:
        assert question["lang"] == "ru"
        assert persona_models.answer_script_ok(question["lang"], "Привет! Я Lumen.") is True
        assert persona_models.answer_script_ok(question["lang"], "Hello, I am Lumen.") is False


@pytest.mark.parametrize("failure", [None, "target", "question", "judge", "malformed_judge"])
def test_persona_run_returns_nonzero_for_any_evaluation_error(monkeypatch, tmp_path, failure):
    # Error entries must be visible through the process exit code.
    persona_models = _load_persona(monkeypatch)
    data = {"scale": {"2": "ok", "1": "partly", "0": "fail"},
            "questions": [{"id": 1, "lang": "ru", "turns": ["привет"], "expect": "ответ"}]}
    monkeypatch.setattr(persona_models, "load_env", lambda: None)
    monkeypatch.setattr(persona_models, "load_questions", lambda path=None: data)
    monkeypatch.setattr(persona_models, "check_quota_budget", lambda *args: None)
    monkeypatch.setattr(persona_models, "print_report", lambda *args, **kwargs: None)

    def answers(target, questions):
        if failure == "target":
            raise RuntimeError("target failed")
        if failure == "question":
            return {"1": {"turns": ["привет"], "error": "question failed"}}
        return {"1": {"turns": ["привет"], "answer": "Привет!", "script_ok": True}}

    real_judge = persona_models.run_judge

    def judge(*args):
        if failure == "question":
            return real_judge(*args)
        if failure == "judge":
            return {"error": "judge failed", "score": None}
        if failure == "malformed_judge":
            monkeypatch.setattr(persona_models, "call_with_retry", lambda *a, **kw: ("not JSON, criterion 2 mentioned", 1, 1, False))
            monkeypatch.setattr(persona_models.time, "sleep", lambda seconds: None)
            return real_judge(*args)
        return {"score": 2, "reason": "ok"}

    monkeypatch.setattr(persona_models, "collect_answers", answers)
    monkeypatch.setattr(persona_models, "run_judge", judge)
    args = argparse.Namespace(
        questions=None, only=None, models="gemini:gemini-2.5-flash",
        judge="gemini:gemini-2.5-flash", out=str(tmp_path), dry_run=False,
    )
    assert persona_models.cmd_run(args) == (0 if failure is None else 1)
    scores = json.loads((tmp_path / "scores.json").read_text(encoding="utf-8"))
    assert bool(scores["gemini:gemini-2.5-flash"]["errors"]) is (failure is not None)
