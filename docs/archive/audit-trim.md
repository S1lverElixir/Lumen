# Аудит trim: кандидаты на удаление и слияние (фаза A, только отчёт)
> **Historical, frozen snapshot.** This document describes the repository at the date in its title and is not maintained. For current documentation, see the [docs index](../README.md).

> The body below is the original Russian report.


> Исторический снимок на 05.10.2026. Числа (тесты, покрытие) относятся к тому состоянию репозитория; текущее состояние может отличаться.

База: ветка agent/trim от origin/main (bfb0cbf). Ничего не удалено, ничего не закоммичено.
Гейт до изменений: pyflakes чист, pytest 837 passed.

## 1. Базовое покрытие (pytest-cov поставлен глобально, requirements*.txt не тронуты)

Всего тестов: 837. Общее покрытие: 84% (5879 стейтментов, 962 пропущено).

Тестов по файлам: test_bot_admin 31, test_bot_commands 96, test_bot_routes 113,
test_bot_state 164, test_bot_streaming 37, test_bot_tiktok 113, test_bot_transport 28,
test_bot_tts 20, test_lumen_formatting 87, test_lumen_images 10, test_lumen_media 2,
test_lumen_model_speed 7, test_lumen_router_config 71, test_lumen_security 42,
test_lumen_typing_pace 16.

Покрытие по модулям: bot 79%, lumen_admin 64%, lumen_chat_state 81%,
lumen_commands 84%, lumen_errors 94%, lumen_formatting 98%, lumen_images 87%,
lumen_lang 96%, lumen_limits 94%, lumen_media 78%, lumen_media_flow 52%,
lumen_message_core 86%, lumen_message_parse 95%, lumen_model_speed 100%,
lumen_rich 72%, lumen_router_config 94%, lumen_routes 84%, lumen_security 89%,
lumen_state_storage 95%, lumen_streaming 87%, lumen_telegram_transport 74%,
lumen_tiktok 84%, lumen_tiktok_flow 84%, lumen_transport_calls 68%, lumen_tts 85%,
lumen_typing_pace 100%, system_prompt 100%.

Антипаттернов вида "нет assert / сравнение с собой / мок реализует проверяемое"
не найдено. Проверки через grep/интроспекцию исходника найдены 4
(см. T1–T4 ниже). Почти-дубликатов под параметризацию много, основные ниже.

## 2. Тесты: кандидаты на удаление (минус 4 теста, ~38 строк)

| # | Тест | Вердикт | Причина одной строкой |
|---|------|---------|----------------------|
| T1 | test_lumen_formatting: test_md_to_html_code_block_preserves_language_for_syntax_highlighting (строка 517) | delete | Дословный дубль test_md_to_html_code_block (строка 66): тот же вход и assert; оставить ранний, у него комментарий-оглавление. |
| T2 | test_bot_routes: test_gemini_spent_budget_does_not_pretend_blocked (строка 559) | delete | Дословный дубль test_extract_gemini_answer_skips_retry_when_route_budget_spent (строка 355): тот же MALFORMED-сценарий и must_not_run; первый вдобавок меряет время. |
| T3 | test_bot_state: test_split_text_chunks_lives_in_formatting_module (строка 53) | delete | Проверяет тождество `is`, а не поведение: три соседних теста чанков поведение уже покрывают. |
| T4 | test_lumen_formatting: test_streaming_history_uses_summarizing_trim (строка 424) | delete | Grep по исходнику через inspect; проводку стрима через _trim_history уже проверяет поведенческий test_streaming_history_goes_through_summarizing_trim. |

Ожидаемое сокращение: 4 теста, ~38 строк тестов. Покрытие продукта не падает:
T1–T4 не исполняют строки продукта (дубли или интроспекция).

## 3. Тесты: кандидаты на слияние (тестов столько же, минус ~350 строк)

Слияние = один параметризованный тест вместо серии; число кейсов то же,
поэтому покрытие не меняется. Разбито на пачки для коммитов фазы B.

| # | Группа | Файл | Вердикт | Экономия |
|---|--------|------|---------|----------|
| M1 | 6 тестов _classify_model_error + 3 теста _next_fallback_model | test_bot_routes | merge | ~60 строк |
| M2 | OR 429/403-фолбэк, OR/Groq-близнецы (key-scrub, text-trim, usage-лог) | test_bot_routes | merge | ~50 строк |
| M3 | 7 тестов _pick_image_model (6 + case_insensitive) | test_bot_commands + test_lumen_images | merge | ~40 строк |
| M4 | 9 тестов _match_trigger_prefix + 4 теста match_pick_request | test_bot_commands | merge | ~60 строк |
| M5 | Серии _md_to_html/_scrub_latex/_normalize_headers/_normalize_bullet_markers/_split_inline_bullets/_split_inline_numbered/blockquote/spoiler/table/link | test_lumen_formatting | merge | ~80 строк |
| M6 | 7 тестов chunk_tiktok_media + 6 looks_like_video_bytes + 8 original_sound_label + 6 music_page_id + 4 slideshow_slide_urls | test_bot_tiktok | merge | ~120 строк |
| M7 | 6 тестов circuit_breaker + 3 rotate_telegram_proxy | test_bot_transport | merge | ~40 строк |
| M8 | 5 тестов sanitize_mime + is_tiktok/is_youtube + clean_mention + rate_limit_key_* + sentry_scrub_secrets (3) + setup_logging (3) | test_bot_state | merge | ~60 строк |

Итого слияния: ~500 строк тестов, число тестов не меняется.

## 4. Тесты: проверено, оставить (keep с причиной)

- test_module_alias_for_prod_entry: grep по исходнику, но единственная канарейка прод-инцидента (двойной импорт bot.py = вечный 503); keep.
- test_imgmodel_command_and_callback_removed, test_or_no_longer_accepts_attempts_per_model, test_callback_handlers_have_data_prefix_filters: интроспекция как guard удаления; keep.
- test_ru_system_messages_use_informal_ty: точечная выборка вместо полного скана, но полный скан хрупок к новым строкам; keep.
- Пары позитив/негатив (webhook accept/reject, export_state, ban/unban, pick owner/stranger, daily/burst 429): разные ветки, не дубликаты; keep.
- Серии fetch_tikwm_media_data (14) и download_url_bin (13): сильное пересечение, но каждая фиксирует свой датированный инцидент; сливать опасно, keep построчно.
- Датированные комментарии-доказательства не тронуты нигде.

## 5. Код: кандидаты на удаление (минус ~36 строк, поведение то же)

Каждый проверен вручную grep по коду, tests/, docs/, proxy/ (вывод grep сверен лично).

| # | Место | Вердикт | Почему мёртвое | Риск |
|---|-------|---------|----------------|------|
| C1 | lumen_security.py:224 _normalize_for_detection (6 строк) | delete | Одно совпадение во всём репо — само определение; _looks_like_injection_probe делает нормализацию инлайн и функцию не зовёт | Нулевой; файл защищённый — нужно одобрение плана |
| C2–C4 | lumen_message_parse.py:184/191/199 PICK_QUESTIONS, PICK_OPTIONS, PICK_CHOICE_TEMPLATES (~22 строки) | delete | Ноль обращений; живой источник — PICK_TABLE + pick_texts() в lumen_lang.py | Нулевой |
| C5 | lumen_router_config.py:357 GROQ_BASE_URL (1 строка) | delete | Дубль bot.py:263; все использования идут через bot.GROQ_BASE_URL; комментарий-калибровку выше оставить | Низкий; файл защищённый — нужно одобрение плана |
| C6 | lumen_commands.py:1009–1013 второй `if not _is_rec_owner(rec)` (5 строк) | delete | Первая проверка (строка 964) + ветка expiry с return гарантируют: сюда доходит только свой незатухший rec; между ними rec не мутируется | Низкий; покрыт pick-тестами |
| C7 | lumen_routes.py:741–742 `if not chain` (2 строки) | delete | Недостижимо: chain пуст только при пустом model_chain (тогда сработала бы первая ветка) или пустом GEMINI_DEFAULT_CHAIN (11 моделей) | Минимальный |

## 6. Код: дубли/слияния и осознанные keep

| # | Место | Вердикт | Причина |
|---|-------|---------|---------|
| C8 | lumen_commands.py:743–786 одинаковый owner+private guard в cmd_ban/cmd_unban/cmd_banlist | merge (необязательно) | Дословный тройной повтор; вынос в хелпер сэкономит ~12 строк, но guard приватности чувствителен — только с прогоном ban-тестов |
| C9 | lumen_formatting.py Phase 0 (320–333 vs 479–488) и bold/italic/strike (391–393 vs 565–567) | keep | Намеренный параллелизм двух рендер-путей с комментариями про паритет стрим/финал; сведение в хелпер грозит расхождением рендера |
| C10 | lumen_lang.py group_history_notice по-английски в PACK_* | keep | Не дубль, а осознанный английский фолбэк для языков вне core-шестёрки |

## 7. Итоговая арифметика (если одобрено всё)

- Удаления: 4 теста, ~38 строк тестов + ~36 строк кода = ~74 строки.
- Слияния M1–M8: ~500 строк тестов, число тестов то же.
- Всего: ~570 строк, минус 4 теста. Поведение бота не меняется.
- Покрытие после фазы B перемеряется; если какой-то модуль упадёт >1 п.п. — тесты верну.

Фаза B — только после одобрения: пачками, один коммит на пачку, гейт после каждой.
Порядок: C2–C4, C6–C7 (незащищённые файлы) → T1–T4 → C1, C5 (защищённые) → M-пачки.

## 8. Фаза B: итог выполнения (05.10.2026)

Выполнено всё, кроме C8 и слияния sentry-трио (почему — ниже).
Коммитов 12, все на ветке agent/trim, ничего не запушено. Гейт зелен после каждой пачки.

Коммиты: удаление PICK_*; второй проверки владельца pick; пустой ветки chain;
4 тестов-дублей; _normalize_for_detection; дубля GROQ_BASE_URL; слияния
routes / commands+images / formatting / tiktok / transport / state.

Убрано: 4 тестовые функции, чистыми строками −437 (507 добавлений, 944 удалений).
Собрано pytest: было 837, стало 893 — рост за счёт разбивки многоassertных
тестов на параметрические кейсы; все старые кейсы сохранены, плюс один усилен
(is_youtube для youtube.com/watch раньше не проверялся вообще).
Поведение бота не менялось (только тесты и мёртвый код).

Покрытие до → после: TOTAL 84% → 84%; lumen_security 89% → 93% (ушёл
непокрытый хелпер); lumen_chat_state 81% → 82% (пограничное округление, +1
строка); остальные модули без изменений. Падений >1 п.п. нет,
возвращать тесты не пришлось.

Пропущено: C8 (общий guard для cmd_ban/cmd_unban/cmd_banlist) — читается
понятнее в лоб, выигрыш 12 строк не стоит ещё одного касания трёх хендлеров;
слияние трёх sentry-тестов — разные наборы подменяемых секретов, слияние
усложнило бы сетап ради ~15 строк. Остальное из keep-раздела отчёта не тронуто.
