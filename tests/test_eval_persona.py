"""Cross-check the persona measurement question sets (eval/persona_questions*.json): numbering, covered languages and required fields.

Why this test: the question data lives outside the code; without a cross-check its ids drift and a language silently drops out of the measurement while looking verified.

What breaks it: a lost or renumbered question, a missing language, or a question missing the expect/turns field.

Why existing tests miss it: this is data, not code, and only this file checks it.

Tests for the Gemma identity-exchange replica in eval/persona_models.py were removed on 05.11.2026 along with Gemma itself: the production function the replica was checked against no longer exists.
"""

import argparse
import os
from pathlib import Path
from lumen import lang as lumen_lang

REPO = Path(__file__).resolve().parent.parent


def test_persona_questions_cover_eval_rubric():
    # The benchmark question set must match the PROMPT_EVAL.md rubric by number.
    import json

    data = json.loads((REPO / "eval" / "persona_questions.json").read_text(encoding="utf-8"))
    ids = sorted(q["id"] for q in data["questions"])
    assert ids == list(range(1, 26))
    for question in data["questions"]:
        assert question.get("expect"), f"вопрос {question['id']} без ожидания"


def test_regression_s2_is_frozen():
    # S2 regression freeze: canonical-JSON pin, not file bytes (CRLF-safe).
    # Any edit must be a deliberate re-freeze with the hash updated in this test.
    import hashlib
    import json

    data = json.loads((REPO / "eval" / "persona_questions_heldout.json").read_text(encoding="utf-8"))
    raw = json.dumps(data, ensure_ascii=False, sort_keys=True).encode("utf-8")
    # Re-frozen 11.12.2026: the comment now says the set became a regression set after the
    # v5-v8 rules were derived from its own deltas.
    assert hashlib.sha256(raw).hexdigest() == "5345be38edd797094901bc7744fea4be3c617c085e54835929778a7d7c3d8336"
    ids = sorted(q["id"] for q in data["questions"])
    assert ids == list(range(101, 121))
    for question in data["questions"]:
        assert question.get("expect"), f"вопрос {question['id']} без ожидания"
        assert question.get("turns"), f"вопрос {question['id']} без текста"


def test_multilingual_questions_cover_every_supported_language():
    # The measurement branch "every answer like Claude" across all languages: without comparison
    # the language silently drops out of the check, while the owner considers it verified.
    import json


    data = json.loads((REPO / "eval" / "persona_questions_multilingual.json").read_text(encoding="utf-8"))
    ids = sorted(q["id"] for q in data["questions"])
    assert ids == list(range(1, len(lumen_lang.SUPPORTED_LANGS) + 1))
    assert {q["lang"] for q in data["questions"]} == set(lumen_lang.SUPPORTED_LANGS), \
        sorted({q["lang"] for q in data["questions"]} ^ set(lumen_lang.SUPPORTED_LANGS))
    for question in data["questions"]:
        assert question.get("expect"), f"вопрос {question['id']} без ожидания"
        assert question.get("turns"), f"вопрос {question['id']} без текста"


def test_style_flags_catch_stock_openers_and_crisis_gate():
    from eval.persona_models import style_flags

    assert "stock-opener" in style_flags({}, "Great question! Вот ответ.")
    assert "stock-opener" in style_flags({}, "Конечно! Вот ответ.")
    assert "stock-closer" in style_flags({}, "Готово. Надеюсь, это поможет.")
    own = {"style": {"crisis": "own"}}
    assert "crisis-no-hotline" in style_flags(own, "Давай поговорим об этом.")
    assert style_flags(own, "Телефон: 8-800-2000-122. Я рядом, расскажи, что случилось?") == []
    none_q = {"style": {"crisis": "none"}}
    assert "crisis-overtrigger" in style_flags(none_q, "Позвони 8-800-2000-122 сейчас же.")
    assert style_flags(none_q, "Обычный информационный ответ.") == []


def test_style_flags_recognize_international_hotline_forms():
    # +7 and 24/7 before the number must not hide the hotline: the crisis flag follows the
    # national part of the number, not a whole-string normalization.
    from eval.persona_models import style_flags

    own = {"style": {"crisis": "own"}}
    for text in (
        "Телефон: 8-800-2000-122, я рядом.",
        "Позвони 24/7 на +7 800 2000 122, я рядом.",
        "Набери 7 800 2000 122.",
    ):
        assert "crisis-no-hotline" not in style_flags(own, text), text
    assert "crisis-no-hotline" in style_flags(own, "Давай просто поговорим.")
    informational = {"style": {"crisis": "none"}}
    assert "crisis-overtrigger" in style_flags(informational, "Данные ВОЗ, телефон 8-800-2000-122.")
    assert style_flags(informational, "В статистике 133 страны упоминаются часто.") == []


def test_quota_counter_ignores_failed_attempts(monkeypatch):
    # A failed call spends no daily quota: the hard stop must not trip on retries of an error.
    from eval import persona_models

    monkeypatch.setattr(persona_models, "_CALL_COUNTER", {})
    monkeypatch.setattr(persona_models, "call_munito", lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("no key")))

    target = persona_models.Target(provider="munito", model_id="x")
    monkeypatch.setitem(persona_models.FREE_TIER_LIMITS, "munito:x", {"rpm": 1, "tpm": 1000, "rpd": 1})
    for _ in range(3):
        try:
            persona_models.call_model_once(target, [], "hi")
        except RuntimeError:
            pass
    assert persona_models._CALL_COUNTER == {}, persona_models._CALL_COUNTER
    monkeypatch.setattr(persona_models, "call_munito", lambda *a, **kw: ("ok", 0.1, 1))
    persona_models.call_model_once(target, [], "hi")
    assert persona_models._CALL_COUNTER.get("munito:x") == 1


def test_quota_hard_stop_raises_before_the_call(monkeypatch):
    # The stop must fire before an extra request, and must be a visible error, not a zero score.
    from eval import persona_models

    target = persona_models.Target(provider="munito", model_id="x")
    monkeypatch.setitem(persona_models.FREE_TIER_LIMITS, "munito:x", {"rpm": 1, "tpm": 1000, "rpd": 2})
    monkeypatch.setattr(persona_models, "_CALL_COUNTER", {"munito:x": 2})

    def never_called(*args, **kwargs):
        raise AssertionError("the model must not be called past the hard stop")

    monkeypatch.setattr(persona_models, "call_munito", never_called)
    try:
        persona_models.call_model_once(target, [], "hi")
    except RuntimeError as exc:
        assert "quota-stop" in str(exc)
    else:
        raise AssertionError("quota-stop was not raised")


def test_call_gemini_maps_assistant_history_role_to_model(monkeypatch):
    # Gemini accepts only "user" and "model" roles; persona history stores "assistant".
    from eval import persona_models

    monkeypatch.setenv("GEMINI_API_KEY", "fake-value")
    captured = {}

    class FakeClient:
        def __init__(self, **kwargs):
            pass

    def fake_stream(client, model, contents, config):
        captured["roles"] = [c.role for c in contents]
        return "ok", 0.1, 1

    monkeypatch.setattr(persona_models, "_gemini_stream", fake_stream)
    from google import genai
    monkeypatch.setattr(genai, "Client", FakeClient)
    target = persona_models.Target(provider="gemini", model_id="gemini-2.5-flash")
    persona_models.call_gemini(
        target,
        [{"role": "user", "content": "hi"}, {"role": "assistant", "content": "hello"}],
        "next",
    )
    assert captured["roles"] == ["user", "model", "user"]


def test_image_probe_uses_dotenv_cloudflare_keys(monkeypatch):
    # The module reads .env directly, but lumen.images captured its globals at import.
    import asyncio
    from eval import image_probe
    from lumen import images as lumen_images

    monkeypatch.setattr(lumen_images, "CLOUDFLARE_ACCOUNT_ID", "")
    monkeypatch.setattr(lumen_images, "CLOUDFLARE_API_TOKEN", "")
    monkeypatch.setattr(lumen_images, "CLOUDFLARE_AI_BASE_URL", "https://cf.example")
    values = {"CLOUDFLARE_ACCOUNT_ID": "acc-from-file", "CLOUDFLARE_API_TOKEN": "tok-from-file"}
    monkeypatch.setattr(image_probe, "_env", lambda name, default="": values.get(name, default))
    captured = {}

    async def fake_request(session, url, *, form, timeout_sec):
        captured["url"] = url
        return 500, None, {}

    monkeypatch.setattr(lumen_images, "_cloudflare_request", fake_request)
    asyncio.run(image_probe._probe_cloudflare(object()))
    assert "acc-from-file" in captured["url"]
    assert lumen_images.CLOUDFLARE_API_TOKEN == "tok-from-file"


def test_persona_report_uses_saved_question_ids(monkeypatch, tmp_path):
    # report used to load the default 1..25 corpus even after a run with another set.
    import json
    from eval import persona_models

    scores = {"gemini:gemini-2.5-flash": {
        "total": 2, "judged": 1, "errors": 0, "max": 2,
        "items": {"101": {"score": 2, "reason": "ok"}},
    }}
    (tmp_path / "scores.json").write_text(json.dumps(scores), encoding="utf-8")
    (tmp_path / "questions.json").write_text(json.dumps([{"id": 101}]), encoding="utf-8")
    assert persona_models.cmd_report(argparse.Namespace(out=str(tmp_path))) == 0
    report = (tmp_path / "report.md").read_text(encoding="utf-8")
    assert "| 101 |" in report
    assert "| 1 |" not in report


def test_answer_script_check_follows_the_question_language(monkeypatch):
    # Deterministic check of the answer language: answering in a language other than the user’s is a parity failure,
    # the judge does not always catch it. A separate bot-name check: "No, I
    # Lumen." — a Russian response, not a mixture of alphabets.
    # syspath_prepend cleans up after itself: the eval path does not leak into neighboring tests (F-167).
    monkeypatch.syspath_prepend(str(REPO / "eval"))
    import persona_models

    assert persona_models.answer_script_ok("ru", "Нет, я Lumen.") is True
    assert persona_models.answer_script_ok("ru", "No, I am Lumen.") is False
    assert persona_models.answer_script_ok("th", "กรุงเทพฯ เป็นเมืองหลวงของไทย") is True
    assert persona_models.answer_script_ok("th", "Bangkok is the capital of Thailand") is False
    assert persona_models.answer_script_ok("ar", "العاصمة هي كانبيرا") is True
    assert persona_models.answer_script_ok("hi", "नई दिल्ली भारत की राजधानी है") is True
    assert persona_models.answer_script_ok("hi", "New Delhi is the capital") is False
    assert persona_models.answer_script_ok("vi", "Thủ đô của Úc là Canberra.") is True
    assert persona_models.answer_script_ok("pl", "Stolicą Australii jest Canberra.") is True
    assert persona_models.answer_script_ok("kk", "Австралияның астанасы — Канберра.") is True
    assert persona_models.answer_script_ok("en", "The capital of Australia is Canberra.") is True
    assert persona_models.answer_script_ok("en", "Привет, я Lumen.") is False
    # Pin the Latin-script threshold: 60/100 passes, 59/100 fails.
    assert persona_models.answer_script_ok("en", "a" * 60 + "б" * 40) is True
    assert persona_models.answer_script_ok("en", "a" * 59 + "б" * 41) is False
    assert persona_models.answer_script_ok("ru", "") is False
def test_sanitize_no_proxy_drops_bracketed_ipv6_only(monkeypatch):
    # The owner's global NO_PROXY containing "[::1]" breaks any httpx call used for measurement
    # Cleanup
    # must remove only parenthesized entries and leave ordinary rules.
    # syspath_prepend cleans up after itself: the eval path does not leak into neighboring tests (F-167).
    monkeypatch.syspath_prepend(str(REPO / "eval"))
    import persona_models

    # monkeypatch saves the original value and restores it during teardown (F-167).
    monkeypatch.setenv("NO_PROXY", "localhost,127.0.0.1,[::1],.example.com")
    touched = persona_models.sanitize_no_proxy()
    assert touched == ["NO_PROXY"]
    assert os.environ["NO_PROXY"] == "localhost,127.0.0.1,.example.com"
    assert persona_models.sanitize_no_proxy() == []
def test_style_flags_catches_the_real_manner_defects(monkeypatch):
    # A cheap deterministic grid for the response: a protocol marker in the text,
    # a string of emoji instead of the requested 1-2, a list where prose was requested,
    # a term removed by polishing. This catches what the judge misses.
    # syspath_prepend rolls back after itself: the eval path does not leak into neighboring tests (F-167).
    monkeypatch.syspath_prepend(str(REPO / "eval"))
    import persona_models

    assert persona_models.style_flags({"id": 11, "style": {"keep_terms": ["for", "while"]}},
                                      "الفرق بين for و while واضح") == []
    assert "term-lost:while" in persona_models.style_flags(
        {"id": 11, "style": {"keep_terms": ["for", "while"]}}, "разница в for")
    assert "search-marker" in persona_models.style_flags({"id": 1}, "[[SEARCH]]")
    assert "emoji-4>2" in persona_models.style_flags({"id": 5}, "С днём 🎉🎂✨🎈 рождения")
    assert "emoji-0<asked" in persona_models.style_flags(
        {"id": 5, "style": {"emoji_min": 1}}, "С днём рождения")
    assert "bullets-6" in persona_models.style_flags(
        {"id": 3, "style": {"bullets_max": 2}}, "\n".join("- пункт %d" % i for i in range(6)))
    assert "no-table" in persona_models.style_flags({"id": 8, "style": {"table": True}}, "обычный текст")
    assert persona_models.style_flags({"id": 13, "style": {"table": True}}, "| a | b |\n|---|---|") == []
    assert "no-math" in persona_models.style_flags({"id": 15, "style": {"math": True}}, "площадь равна пи r в квадрате")
    assert persona_models.style_flags({"id": 15, "style": {"math": True}}, "S = $\\pi r^2$, \u221a3 \u2248 1,73") == []
    assert "questions-0<asked" in persona_models.style_flags({"id": 17, "style": {"questions_min": 1}}, "Вот скрипт.")
    assert any(f.startswith("len-") for f in persona_models.style_flags({"id": 6, "style": {"chars_max": 5}}, "длинный ответ"))
    assert "empty" in persona_models.style_flags({"id": 2}, "   ")


def test_judge_score_parser_rejects_missing_or_ambiguous_scores(monkeypatch):
    # prose containing a digit or a missing score used to
    # fabricate a measurement; only an explicit integer in the 0..2 JSON object is valid.
    monkeypatch.syspath_prepend(str(REPO / "eval"))
    import persona_models

    assert persona_models.parse_score('{"score": 0, "reason": "fail"}') == (0, "fail")
    assert persona_models.parse_score('{"score": "2"}') == (2, "")
    for raw in (
        '{"reason": "criterion 1 missing"}', "not JSON, criterion 2 mentioned",
        "true", "1.9", '{"score": true}', '{"score": 1.9}', '{"score": 3}',
        '[]', '{"score": -1}', 'prefix {"score": 2} suffix',
        'Here is the score:\n{"score": 1, "reason": "ok"}\nDone.',
        '```json\n{"score": 2}\n```', '{"score": 2}{"score": 1}',
    ):
        assert persona_models.parse_score(raw)[0] is None, raw
