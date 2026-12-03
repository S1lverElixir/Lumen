# -*- coding: utf-8 -*-
"""Регресс круга 19: легаси-снапшоты v0/v1 с сырыми объектами провайдера."""
import lumen.admin as la
import lumen.chat_state as lcs
import lumen.memory as lm
import lumen.message_core as lmc
import lumen.state_storage as lss
from lumen import chat_state as lumen_chat_state

CID = 991919001


def _legacy_snapshot():
    """Форма v1 из диапазона 9a08963..b4e7bbc: content — сырой объект провайдера."""
    return {
        "schema_version": 1,
        "history": [
            {"role": "user", "content": {"role": "user", "content": "Текст вопроса"}},
            {"role": "assistant", "content": [{"type": "text", "text": "Текст ответа"}]},
        ],
        "recent_media_ids": {},
        "user_names": {},
        "ctx": ["Alice: фон"],
        "last_activity": 1.0,
        "lang": "ru",
    }


def test_legacy_snapshot_keeps_validatable_contract():
    # Корень находки: снятый после загрузки снапшот переставал проходить собственный
    # контракт v2, поэтому следующая перезагрузка отправляла чат в карантин, а
    # /export_state давал 503 на весь инстанс (круг 19).
    try:
        lumen_chat_state._restore_single_chat(CID, _legacy_snapshot())
        snapshot = lss._serialize_chat_state(lcs.chat_state[CID])
        assert lss._validate_chat_snapshot(snapshot), "снятый снапшот вне контракта v2"
        payload = {
            "export_schema_version": 1, "complete": True, "exported_at": "x",
            "chat_count": 1, "chats": {str(CID): snapshot},
            "global_quota": dict(lcs.GLOBAL_QUOTA),
        }
        assert la._validate_export_snapshot(payload), "/export_state отдал бы 503"
    finally:
        lcs.chat_state.pop(CID, None)


def test_legacy_snapshot_restores_plain_text_history():
    # Следствие: читатели истории предполагают str, а не словарь провайдера.
    try:
        lumen_chat_state._restore_single_chat(CID, _legacy_snapshot())
        state = lcs.chat_state[CID]
        assert [e["content"] for e in state["history"]] == [
            "Текст вопроса", "Текст ответа", "фон",
        ]
        # Перезагрузка снятого снапшота обязана проходить без карантина.
        snapshot = lss._serialize_chat_state(state)
        lcs.chat_state.pop(CID)
        lumen_chat_state._restore_single_chat(CID, snapshot)
        assert len(lcs.chat_state[CID]["history"]) == 3
    finally:
        lcs.chat_state.pop(CID, None)


def test_legacy_media_non_list_is_dropped():
    snapshot = _legacy_snapshot()
    snapshot["history"].append({"role": "user", "content": "медиа не список", "media": 5})
    try:
        lumen_chat_state._restore_single_chat(CID, snapshot)
        state = lcs.chat_state[CID]
        assert "media" not in state["history"][-1]
        # На HEAD reversed(5) давал TypeError прямо в читателе медиа.
        assert lm.recent_media(state, "photo", window=None, max_items=1) == []
    finally:
        lcs.chat_state.pop(CID, None)


def test_history_readers_survive_poisoned_current_snapshot():
    # Defense-in-depth: файлы v2 с dict-content уже записаны до фикса, поэтому
    # читатели обязаны выдерживать их и без нормализации при загрузке (круг 19).
    state = {
        "history": [
            {"role": "user", "content": {"content": "Вопрос словарём достаточно длинный"}},
            {"role": "assistant", "content": [{"type": "text", "text": "Ответ словарём"}]},
        ],
        "interrupted": True,
    }
    assert lmc._previous_user_text(state) == "Вопрос словарём достаточно длинный"[:300]
    assert lmc._continue_after_interrupt(state, "продолжи").startswith(
        "Вопрос словарём достаточно длинный")
    assert lm.entry_plain_text({"role": "user", "text": "  только text  "}) == "только text"
    assert lm.entry_plain_text({"role": "user", "content": 7}) == ""
    assert lm.entry_plain_text(None) == ""


def test_legal_string_history_is_not_rewritten():
    # Нормализация не должна менять легальные str-истории: иначе фикс сам по себе
    # стал бы источником расхождения контекста после рестарта.
    history = [
        {"role": "user", "content": "обычный вопрос", "ts": 1.0, "sender": "Petr"},
        {"role": "assistant", "content": "обычный ответ"},
        {"role": "user", "content": "медиа", "media": [{"file_id": "f", "mime": "image/jpeg"}]},
    ]
    assert lcs._normalize_legacy_history(history) == history
