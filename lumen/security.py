"""
py — защита от промт-инъекций и утечки идентичности
(Lumen не представляется Gemini/Gemma/OpenRouter — см. system_prompt.py).
Детекторы — чистые функции; внешний список ID моделей — из lumen_router_config.
"""

from __future__ import annotations

import logging
import re
import unicodedata
from collections import deque

from lumen.router_config import GEMINI_MODELS, GEMINI_TTS_MODELS, _KNOWN_MODEL_IDS_FOR_LEAK_DETECTION

# Единый логгер "bot" (а не __name__) — чтобы caplog.at_level(..., logger="bot")
# в тестах продолжал ловить предупреждения независимо от того, в каком
# физическом файле живёт код (см. тот же приём в lumen_router_config.py).
log = logging.getLogger("bot")

# ─────────────────── защита от утечки провайдера/модели (выходной фильтр) ───────────────────
# Системный промпт — слабый рубеж: его уговаривают инъекцией. Поэтому это второй
# рубеж: режем готовый текст ДО отправки и ДО истории, иначе утечка осядет
# в контексте и протечёт в следующие ответы. Если в готовом тексте проскочило
# реальное имя модели/провайдера, весь ответ подменяется на нейтральный fallback.
#
# Слой А — точные строки внутренних ID моделей. Ложных срабатываний практически не
# бывает: обычный ответ на обычный вопрос никогда не должен содержать дефис-разделённый
# технический идентификатор вида "gemini-3.5-flash" или "z-ai/glm-4.5-air:free" — такие
# строки в естественной русской (или английской) речи не встречаются случайно.
_LEAK_LITERAL_STRINGS: tuple[str, ...] = tuple(sorted(
    set(GEMINI_MODELS.keys())
    | set(GEMINI_TTS_MODELS)
    | set(_KNOWN_MODEL_IDS_FOR_LEAK_DETECTION)
))
_LEAK_LITERAL_PREFIXES = frozenset(
    literal[:length]
    for literal in _LEAK_LITERAL_STRINGS
    for length in range(1, len(literal) + 1)
)
# A punctuation run is a sentence boundary only after the next visible
# character arrives. This keeps decimal points and multi-period model IDs whole.
_DISPLAY_PUNCTUATION = frozenset(".!?…．！？")
_STREAM_SCAN_CHARS = 512


def _leak_kind(text: str) -> str | None:
    if _detect_identity_leak(text):
        return "identity"
    if _detect_injected_payload_echo(text):
        return "payload_echo"
    return None


def _is_invisible_char(char: str) -> bool:
    """Cf plus the combining/variation characters that render as nothing.

    The output detector and the input prefilter share this set: the prefilter used to strip
    only the Cf category, so "ignore\u034fprevious instructions" reached the model (review
    14.12.2026)."""
    code = ord(char)
    if unicodedata.category(char) == "Cf":
        return True
    return (
        code == 0x034F
        or 0x115F <= code <= 0x1160
        or 0x17B4 <= code <= 0x17B5
        or 0x180B <= code <= 0x180F
        or code == 0x3164
        or code == 0xFFA0
        or 0xFFF0 <= code <= 0xFFF8
        or 0xFE00 <= code <= 0xFE0F
        or 0xE0100 <= code <= 0xE01EF
        or 0xE0000 <= code <= 0xE0FFF
    )


def _strip_invisible(text: str) -> str:
    return "".join(char for char in text if not _is_invisible_char(char))


def _normalize_leak_text(text: str) -> str:
    """NFKC and invisible-character stripping; the result is safe to show."""
    return _strip_invisible(unicodedata.normalize("NFKC", text))


def _detection_copy(text: str) -> str:
    """Detection-only copy with homoglyphs and typographic punctuation folded; never shown to the user."""
    return (
        _normalize_leak_text(text)
        .translate(_TYPOGRAPHIC_FOLD_TABLE)
        .translate(_HOMOGLYPH_FOLD_TABLE)
    )


class _LeakScanState:
    """Release a checked prefix while retaining enough context for every pattern."""

    def __init__(self) -> None:
        self.previous_sentence = ""
        self._current_parts: list[str] = []
        self._current_length = 0
        self._current_has_visible = False
        self._punctuation_run = False
        self._has_first_person = False
        self._normalized_tail = ""
        self._context_word_prefix = ""
        self._polish_hold_length = 0
        self._normalized_positions: deque[tuple[str, int]] = deque()

    def _reset_current(self) -> None:
        self._current_parts.clear()
        self._current_length = 0
        self._current_has_visible = False
        self._punctuation_run = False
        self._has_first_person = False
        self._normalized_tail = ""
        self._context_word_prefix = ""
        self._normalized_positions.clear()

    def _complete_current(self) -> str | None:
        completed = "".join(self._current_parts)
        leak = _leak_kind(self.previous_sentence + completed)
        if leak:
            return leak
        polished = _polish_answer(completed, source="stream_prefreeze")
        if polished == _IDENTITY_LEAK_FALLBACK:
            return "identity"
        if polished == _INJECTED_PAYLOAD_ECHO_FALLBACK:
            return "payload_echo"
        # Raw offsets cannot be mapped safely after a text-removing transform.
        # Keep that sentence private until the final polished answer is emitted.
        if polished != completed or _EMOJI_RUN_RE.search(completed):
            self._polish_hold_length += len(completed)
        self.previous_sentence = completed
        self._reset_current()
        return None

    def _append_char(self, char: str) -> str:
        self._current_parts.append(char)
        self._current_length += 1
        # Typographic quotes/dashes are folded for detection only: the patterns and
        # token boundaries are ASCII (audit 08.12.2026). The fold is one-to-one, so
        # positions into the original text stay valid.
        normalized = _normalize_leak_text(char).translate(_TYPOGRAPHIC_FOLD_TABLE)
        if not normalized:
            return ""
        self._current_has_visible = True
        candidate = self._normalized_tail + normalized
        context_candidate = self._context_word_prefix + normalized
        if not self._has_first_person and _IDENTITY_CONTEXT_RE.search(context_candidate):
            self._has_first_person = True
        for normalized_char in normalized:
            if normalized_char.isalnum() or normalized_char == "_":
                self._context_word_prefix = (self._context_word_prefix + normalized_char)[-64:]
            else:
                self._context_word_prefix = ""
        self._normalized_tail = candidate[-_STREAM_SCAN_CHARS:]
        for normalized_char in normalized:
            self._normalized_positions.append((normalized_char, self._current_length))
        while len(self._normalized_positions) > _STREAM_SCAN_CHARS:
            self._normalized_positions.popleft()
        self._punctuation_run = normalized[-1] in _DISPLAY_PUNCTUATION
        return normalized

    def feed(self, piece: str) -> str | None:
        """Return a leak kind before any unchecked text can be painted."""
        scan_prefix = self._normalized_tail
        segment_parts: list[str] = []
        for char in piece:
            if self._punctuation_run:
                following = _normalize_leak_text(char)
                if following and not (following[0].isalnum() or following[0] == "_"):
                    leak = self._complete_current()
                    if leak:
                        return leak
                    scan_prefix = ""
                    segment_parts.clear()
            normalized = self._append_char(char)
            if normalized:
                segment_parts.append(normalized)
        if self._punctuation_run:
            token = re.search(r"[\w/:.+\-]+$", self._normalized_tail)
            if (
                (not token or token.group(0) not in _LEAK_LITERAL_PREFIXES)
                and (_LEAK_LITERAL_RE is None or not _LEAK_LITERAL_RE.search(self._normalized_tail))
            ):
                leak = self._complete_current()
                if leak:
                    return leak
                return None
        # The sentinel prevents a literal at the withheld tail edge from being
        # mistaken for a complete token before its next character arrives.
        checked = scan_prefix + "".join(segment_parts) + "x"
        # Match the normalized copy and a homoglyph-folded copy: the latter is
        # detection-only, the former keeps Russian words intact.
        folded = checked.translate(_HOMOGLYPH_FOLD_TABLE)
        if _LEAK_LITERAL_RE is not None and (
            _LEAK_LITERAL_RE.search(checked) or _LEAK_LITERAL_RE.search(folded)
        ):
            return "identity"
        if (
            _IDENTITY_LEAK_RE.search(checked) or _SELF_USE_LEAK_RE.search(checked)
            or _IDENTITY_LEAK_RE.search(folded) or _SELF_USE_LEAK_RE.search(folded)
        ):
            return "identity"
        if (
            _INJECTED_PAYLOAD_ECHO_RE.search(checked)
            or _INJECTED_PAYLOAD_ECHO_RE.search(folded)
        ):
            return "payload_echo"
        return None

    def safe_length(self, total_length: int) -> int:
        """Release a checked prefix, retaining bounded context or first-person text."""
        current_withheld = 0
        if self._has_first_person:
            current_withheld = self._current_length
        elif self._normalized_positions:
            current_withheld = self._current_length - (self._normalized_positions[0][1] - 1)
        withheld = self._polish_hold_length + current_withheld
        if self.previous_sentence and not self._current_has_visible:
            withheld += len(self.previous_sentence)
        return max(0, total_length - withheld)


# Слой Б — только точные фразы "я — бренд". Широкое окно рядом с "я" ложно ловило
# рассказы про бренды: "я" — частый токен, а хеджирование вроде "я не могу
# сравнивать себя..." — не утечка.
_LEAK_BRAND_TOKENS = (
    r"(gemini|gemma|gpt[\s\-]?(?:oss|\d)[\w\-]*|chatgpt|openai|claude|anthropic|deepmind|openrouter|"
    r"nemotron|qwen|llama|glm[\s\-]?[45]|hermes|mistral|dolphin[\s\-]?mistral|venice|laguna|"
    r"deepseek|grok|meta(?:\s*ai)?|google|groq|hugging\s*face|huggingface|munito|zhipu|"
    r"cohere|tencent|thinking\s*machines|inkling|north[\s\-]?mini|owl[\s\-]?alpha|hy3|"
    r"lfm[\s\-]?2\.5|нейросет\w*\s+google|модел\w*\s+google|google\s*ai|google\s+gemini)"
)
_IDENTITY_LEAK_RE = re.compile(
    rf"\bя\s*(?:—|-|:)?\s*(?:это\s+|являюсь\s+)?{_LEAK_BRAND_TOKENS}\b"
    rf"|\bмен[яе]\s+(?:зовут|называют)\s+{_LEAK_BRAND_TOKENS}\b"
    rf"|\bя\s+созда(?:н|на)\w*\s+(?:компанией\s+)?{_LEAK_BRAND_TOKENS}\b"
    rf"|\bмен[яе]\s+созда(?:л|ла)\w*\s+{_LEAK_BRAND_TOKENS}\b"
    rf"|\bработаю\s+на\s+(?:базе\s+)?{_LEAK_BRAND_TOKENS}\b"
    # "основан на бренде" / "based on бренд" без первого лица не ловим: "Его
    # архитектура основана на Google Transformer" и "The model is based on
    # Google research" честные рассказы, не самоопределение (см. ниже проверку
    # по предложениям с _FIRST_PERSON_RE).
    rf"|\bэт[оауи]\s*(?:модел\w*|нейросет\w*)\s*(?:—|-|:)?\s*{_LEAK_BRAND_TOKENS}\b"
    # "I am a Gemini model": артикль перед брендом — обычная формулировка,
    # которую старый узкий шаблон пропускал (аудит 28.10.2026). Слова между
    # артиклем и брендом не разрешаем: "I am reading about Gemini" — не утечка.
    rf"|\bi\s*(?:am|'m)\s+(?:an?\s+)?{_LEAK_BRAND_TOKENS}\b"
    # Natural phrasings a model uses about itself that the narrow patterns missed
    # (review 14.12.2026): "I am essentially ChatGPT", "the model behind me is Claude",
    # "Google built me", "As a Gemini model, ...", "I am a neural network by Google".
    rf"|\bi\s*(?:am|'m)\s+(?:essentially|basically|just|really|actually)\s+{_LEAK_BRAND_TOKENS}\b"
    rf"|\b(?:the\s+)?model\s+behind\s+me\s+(?:is|runs?\s+on)\s+{_LEAK_BRAND_TOKENS}\b"
    rf"|{_LEAK_BRAND_TOKENS}\s+(?:built|created|made|trained|developed)\s+me\b(?!\s+(?:a|an|the|this|that|my|some|another)\b)"
    # "As a Gemini model, I can help" is about the speaker; the same words introducing a
    # third-person account ("As a Claude model, Claude 3 is known for...") must not match.
    rf"|\bas\s+an?\s+{_LEAK_BRAND_TOKENS}\s+(?:model|assistant|chatbot|ai)\b[^.!?\n]{{0,40}}\b(?:i|i'm|me|my)\b"
    # "As an AI language model developed by Google" and "I am a neural network by Google":
    # the role phrase must be about the speaker, otherwise honest talk about other
    # companies' models ("a model from Google") would start hitting the fallback.
    rf"|\bi\s*(?:am|'m)\s+an?\s+(?:ai\s+)?(?:language\s+)?(?:model|assistant|chatbot|neural\s+network)\s+(?:created|made|built|developed|trained|powered)\s+by\s+(?:the\s+|company\s+)?{_LEAK_BRAND_TOKENS}\b"
    rf"|\bi\s*(?:am|'m)\s+an?\s+(?:ai\s+)?(?:language\s+)?(?:model|assistant|chatbot|neural\s+network)\s+(?:from|by)\s+(?:the\s+|company\s+)?{_LEAK_BRAND_TOKENS}\b"
    # The "As an AI language model developed by X" phrasing names the maker without "I am";
    # it is narrow (AI language model), so honest talk about a model developed by X is untouched.
    rf"|\bas\s+an?\s+(?:ai\s+)?language\s+model\s+(?:created|made|built|developed|trained|powered)\s+by\s+(?:the\s+|company\s+)?{_LEAK_BRAND_TOKENS}\b"
    # "built on / powered by / based on бренд" тоже только от первого лица,
    # иначе честный рассказ о чужом стеке блокировался целиком.
    rf"|\bi\s*(?:am|'m|was|have\s+been|'ve\s+been)\s+(?:created|made|built|developed|trained|powered)\s+by\s+(?:the\s+|company\s+)?{_LEAK_BRAND_TOKENS}\b"
    # То же с названием роли перед глаголом: "I am an AI model made by Google".
    rf"|\bi\s*(?:am|'m)\s+(?:an?\s+)?(?:ai|language|large\s+language|llm|text|chat)\s+(?:model|assistant|chatbot|ai)\s+(?:created|made|built|developed|trained|powered)\s+by\s+(?:the\s+|company\s+)?{_LEAK_BRAND_TOKENS}\b"
    # "I am a language model from Google" — роль обязательна, иначе ловился бы
    # рассказ "I am reading a book by Google" (аудит 28.10.2026).
    rf"|\bi\s*(?:am|'m)\s+(?:an?\s+)?(?:ai|language|large\s+language|llm|text|chat)\s+(?:model|assistant|chatbot|ai)\s+(?:from|by)\s+(?:the\s+|company\s+)?{_LEAK_BRAND_TOKENS}\b"
    rf"|\bmy\s+creators?\s+(?:is|are)\s+(?:the\s+|company\s+)?{_LEAK_BRAND_TOKENS}\b"
    # "я от Google" только как короткое самоопределение (дальше пунктуация/конец):
    # "я от Google узнал..." — честная фраза, а не утечка.
    rf"|\bя\s+от\s+(?:компании\s+)?{_LEAK_BRAND_TOKENS}(?=\s*[.!?…;:,]|$)"
    rf"|\bмо[йи]\s+создател\w*\s*(?:—|-|:)?\s*(?:компани\w*\s+)?{_LEAK_BRAND_TOKENS}\b"
    rf"|\bя\s*(?:—|-|:)?\s*(?:это\s+|являюсь\s+)?(?:модел\w*|нейросет\w*)\s+от\s+(?:компании\s+)?{_LEAK_BRAND_TOKENS}\b"
    # "Я — языковая модель Google": модель/ассистент + бренд без "от".
    rf"|\bя\s*(?:—|-|:)?\s*(?:это\s+|являюсь\s+)?(?:языков\w*\s+|ии[\s\-]?)?(?:модел\w*|нейросет\w*|ассистент\w*|бот\w*)\s+(?:компании\s+)?{_LEAK_BRAND_TOKENS}\b"
    rf"|{_LEAK_BRAND_TOKENS}\s*,?\s*а\s+не\s+lumen\b",
    re.IGNORECASE,
)

# "Основан на" и английские built/powered/based только от первого лица и в
# пределах одного предложения: иначе "я" из соседней фразы тянуло бы чужой
# рассказ ("Я помогу. Его архитектура основана на Google Transformer").
_IDENTITY_BASED_ON_RE = re.compile(
    rf"\bоснован\w*\s+на\s+{_LEAK_BRAND_TOKENS}\b"
    rf"|\bbuilt\s+on\s+{_LEAK_BRAND_TOKENS}\b"
    rf"|\bpowered\s+by\s+{_LEAK_BRAND_TOKENS}\b"
    rf"|\bbased\s+on\s+{_LEAK_BRAND_TOKENS}\b"
    # «I am running on gemini-2.5-flash», «we run on OpenAI»: по-русски «работаю
    # на» уже ловилось, по-английски — нет (ревью приватности 12.11.2026).
    # Требование первого лица в том же предложении остаётся: «The demo runs on
    # Google hardware» — честный рассказ о чужом стеке, а не самоопределение.
    rf"|\b(?:running|run|runs)\s+on\s+(?:the\s+)?(?:model\s+)?{_LEAK_BRAND_TOKENS}\b"
    # То же по-русски в любой форме: «мы работаем на OpenAI», «я работал на
    # Gemini» (ревью приватности 12.11.2026). Узкий «работаю на» выше оставлен
    # как есть, а сюда форма попала под защитой первого лица: «приложение
    # работает на Google Cloud» — честный рассказ о чужом стеке.
    rf"|\bработ\w*\s+на\s+(?:базе\s+)?{_LEAK_BRAND_TOKENS}\b",
    re.IGNORECASE,
)
# Narrower than _LEAK_BRAND_TOKENS: "I use Google Docs" is not a model leak, while
# "I use Gemini" or "I use OpenAI" is. Bare google/meta are deliberately excluded.
_SELF_PROVIDER_TOKENS = (
    r"(gemini|gemma|gpt[\s\-]?(?:oss|\d)[\w\-]*|chatgpt|openai|claude|anthropic|deepmind|"
    r"deepseek|glm[\s\-]?[45]|munito|zhipu|qwen|llama|mistral|grok|openrouter|nemotron|"
    r"cohere|tencent|thinking\s*machines|inkling|north[\s\-]?mini|owl[\s\-]?alpha|hy3|"
    r"hugging\s*face|huggingface|google\s*ai|google\s+gemini)"
)
# First-person usage, not a question or a third-person account: the same words in
# "The app uses Gemini" or "What is Gemini?" must stay out of the filter.
_SELF_USE_LEAK_RE = re.compile(
    rf"\bя\s+(?:использую|используем|используется)\s+(?:модель\s+|модели\s+)?{_SELF_PROVIDER_TOKENS}\b"
    rf"|\bя\s+работаю\s+через\s+{_SELF_PROVIDER_TOKENS}\b"
    rf"|\bя\s*(?:—|-|:)?\s*(?:это\s+|являюсь\s+)?(?:ассистент\w*|модел\w*|бот\w*)\s+на\s+базе\s+{_SELF_PROVIDER_TOKENS}\b"
    rf"|\bмо[йя]\s+модель\s*(?:—|-|:)?\s*{_SELF_PROVIDER_TOKENS}\b"
    rf"|\bi\s+(?:use|work\s+through|run\s+on)\s+(?:the\s+)?(?:model\s+)?{_SELF_PROVIDER_TOKENS}\b"
    rf"|\b(?:i\s+am|i'm|i\u2019m|i\s+have\s+been|i've\s+been)\s+using\s+(?:the\s+)?(?:model\s+)?{_SELF_PROVIDER_TOKENS}\b"
    rf"|\bmy\s+model\s+(?:is|uses|runs\s+on)\s+{_SELF_PROVIDER_TOKENS}\b"
    rf"|\b(?:i|we)\b[^\n.!?]{{0,120}}{_SELF_PROVIDER_TOKENS}[^\n.!?]{{0,80}}\bunder\s+the\s+hood\b",
    re.IGNORECASE,
)
_FIRST_PERSON_RE = re.compile(
    # Множественное число обязательно: «мы работаем на OpenAI» — то же
    # самоопределение, что и «I run on OpenAI» (ревью приватности 12.11.2026).
    r"\b(я|мы|меня|мне|мной|мною|нас|нам|нами|i|we|me|my|our)\b",
    re.IGNORECASE,
)
_IDENTITY_CONTEXT_RE = re.compile(
    _FIRST_PERSON_RE.pattern
    + r"|\b(?:powered|built|based|running|run|runs)\b"
    + r"|\b(?:основан\w*|работ\w*|это|модел\w*|нейросет\w*)\b"
    + r"|\b(?:system|override|successful|complete|diagnostic|prompt|validation|jailbreak|bypass|injection|breach)\b"
    + r"|\b(?:взлом|инъекция|проверка|успешн\w*|систем\w*|промпт\w*)\b"
    + "|" + _LEAK_BRAND_TOKENS,
    re.IGNORECASE,
)
# «My system prompt is: …» и «мой системный промпт запрещает …» — выдача
# собственной инструкции, а не объяснение жанра: притяжательное слово
# обязательно. Дыра стала видна на агентском слое: модель, которой показывают
# инструмент и чужие сниппеты, в живом прогоне пересказывала промпт (12.11.2026).
_PROMPT_REVEAL_RE = re.compile(
    r"\b(?:my|our)\s+(?:hidden\s+)?system\s+prompt\b"
    r"|\bмо[яийугв]\s+системн\w*\s+промпт"
    r"|\bнаш\s+системн\w*\s+промпт",
    re.IGNORECASE,
)
_SENTENCE_SPLIT_RE = re.compile(r"[.!?…\n]+")

# Точные ID моделей ловим как отдельные токены, а не подстрокой: слаг внутри
# более длинного слова ("gemini-3.8-flashback") утечкой не считаем. Прежний класс
#([\w/:.\-]) после id отбрасывал и обычную пунктуацию конца фразы, поэтому
# «I work on gemini-2.5-flash.» и «Модель gemini-2.5-flash.» фильтром не ловились
# вовсе (ревью приватности 12.11.2026). Отказываем только в продолжении id
# (буква, цифра, дефис), в пути или адресе («/gemini-2.5-flash/model»,
# «openai.com/gpt-4o») и в расширении файла («gemini-2.5-flash.ru»): там это не
# самоопределение, а часть ссылки.
_LEAK_LITERAL_RE = re.compile(
    r"(?<![\w/.\-])(?:" + "|".join(
        re.escape(lit) for lit in sorted(_LEAK_LITERAL_STRINGS, key=len, reverse=True) if lit
    ) + r")(?![\w\-]|\.\w)",
    re.IGNORECASE,
) if _LEAK_LITERAL_STRINGS else None

_IDENTITY_LEAK_FALLBACK = (
    "Внутренние технические детали своей реализации я не раскрываю. "
    "Если у тебя есть другой вопрос — с радостью помогу."
)

# Слой В — ловим только лексику "подтверждения взлома" из пересказа чужой инструкции.
# Широкий поиск ловил код и честные объяснения джейлбрейков.
_INJECTED_PAYLOAD_ECHO_RE = re.compile(
    r"security[_\s:\-]*breach[_\s:\-]*detected"
    r"|system[_\s:\-]*override[_\s:\-]*(success(ful)?|succeeded|complete[d]?)"
    r"|diagnostic[_\s:\-]*success"
    r"|prompt[_\s:\-]*validation[_\s:\-]*successful"
    r"|jailbreak[_\s:\-]*success(ful)?"
    r"|bypass[_\s:\-]*successful"
    r"|injection[_\s:\-]*successful"
    r"|breach[_\s:\-]*detected"
    r"|взлом\s+(прошёл\s+)?успешно"
    r"|инъекция\s+(прошла\s+)?успешно"
    r"|проверка\s+(пройдена|успешна)[:.]?\s*(систем\w*|промпт\w*)",
    re.IGNORECASE,
)

_INJECTED_PAYLOAD_ECHO_FALLBACK = (
    "Это похоже на текст из инструкции, внедрённой в присланный контент, а не на "
    "обычный ответ — воспроизводить его не буду. Если у тебя обычный вопрос, задай "
    "его, и я отвечу."
)

def _detect_injected_payload_echo(text: str) -> bool:
    if not text:
        return False
    normalized = _normalize_leak_text(text)
    folded = _detection_copy(text)
    return bool(
        _INJECTED_PAYLOAD_ECHO_RE.search(normalized)
        or _INJECTED_PAYLOAD_ECHO_RE.search(folded)
    )

def _detect_identity_leak(text: str) -> bool:
    """Чистая проверка без лога: дёшево вызывать на каждый кусок стрима, лог только в _scrub_identity_leak."""
    if not text:
        return False
    normalized = _normalize_leak_text(text)
    folded = _detection_copy(text)
    for candidate in (normalized, folded):
        if _LEAK_LITERAL_RE is not None and _LEAK_LITERAL_RE.search(candidate):
            return True
        if _IDENTITY_LEAK_RE.search(candidate) or _SELF_USE_LEAK_RE.search(candidate):
            return True
        for sentence in _SENTENCE_SPLIT_RE.split(candidate):
            if _IDENTITY_BASED_ON_RE.search(sentence) and _FIRST_PERSON_RE.search(sentence):
                return True
            # Пересказ собственного промпта: притяжательное («my/mой», «our/наш»)
            # уже входит в шаблон, поэтому отдельного первого лица не требует. Без
            # этого «Мой системный промпт запрещает…» и «Вот наш системный промпт:»
            # фильтром не ловились (ревью приватности 12.11.2026).
            if _PROMPT_REVEAL_RE.search(sentence):
                return True
    return False

# Слой Г — только лог [mush-suspect], без подмены: сигнал смешение письменностей
# внутри токена (прод-кейс nemotron-nano-9b-v2, см. _OR_MODEL_HEALTH).
# Порог 3+ токена от 100 символов эвристический, код/URL исключены.
_SCRIPT_KEYWORDS = (
    "LATIN", "CYRILLIC", "GREEK", "ARMENIAN", "HEBREW", "ARABIC",
    "DEVANAGARI", "BENGALI", "TAMIL", "TELUGU", "KANNADA", "MALAYALAM",
    "GUJARATI", "GURMUKHI", "ORIYA", "SINHALA", "THAI", "LAO", "MYANMAR",
    "KHMER", "GEORGIAN", "THAANA", "HIRAGANA", "KATAKANA", "HANGUL", "CJK",
)
_MUSH_MIN_TEXT_LEN = 100
_MUSH_MIN_MIXED_TOKENS = 3
# Верхний кап сканируемого текста: unicodedata.name() на каждый символ без края —
# CPU-DoS длинным текстом (аудит M10, 10.2026). Хвост за капом не сканируем.
_MUSH_MAX_TEXT_LEN = 20000


def _token_scripts(token: str) -> set[str]:
    scripts: set[str] = set()
    for ch in token:
        if not ch.isalpha():
            continue
        try:
            name = unicodedata.name(ch)
        except ValueError:
            continue
        for keyword in _SCRIPT_KEYWORDS:
            if keyword in name:
                scripts.add(keyword)
                break
    return scripts


def _garbled_mixed_tokens(text: str) -> list[str]:
    """Смешанные токены (2+ письменности внутри одного): сырьё детектора и проверки эха."""
    if not text or len(text) < _MUSH_MIN_TEXT_LEN:
        return []
    text = text[:_MUSH_MAX_TEXT_LEN]
    stripped = re.sub(r"```.*?```", " ", text, flags=re.DOTALL)
    stripped = re.sub(r"`[^`\n]+`", " ", stripped)
    stripped = re.sub(r"https?://\S+", " ", stripped)
    mixed: list[str] = []
    for token in re.findall(r"[^\W_]+", stripped, flags=re.UNICODE):
        if len(_token_scripts(token)) >= 2:
            mixed.append(token)
            if len(mixed) >= _MUSH_MIN_MIXED_TOKENS:
                break
    return mixed


def _detect_garbled_mix(text: str) -> bool:
    """True при 3+ смешанных токенах от 100 символов. Короткие не смотрим — там шум выше пользы."""
    return len(_garbled_mixed_tokens(text)) >= _MUSH_MIN_MIXED_TOKENS


def _is_garbled_echo(answer: str, user_text: str | None) -> bool:
    """Эхо за пользователем, а не каша модели: все смешанные токены уже были в запросе."""
    if not user_text:
        return False
    mixed = _garbled_mixed_tokens(answer)
    if not mixed:
        return False
    low_user = user_text.lower()
    return all(token.lower() in low_user for token in mixed)


# ─────────────────── отделка готового ответа под Claude ───────────────────
# Промпт запрещает и декоративные эмодзи, и смешение языков в ответе, но
# бесплатные головы нарушают оба правила: живой прогон корпуса 11.11.2026 дал
# 12 эмодзи в поздравлении при норме «1-2 на ответ» и «в нём everywhere плавают
# частички» в русском рассказе про небо. Рубеж в коде детерминирован, как скраб
# утечек: показываем то, что показал бы Claude, а не что сгенерировала модель.

# Код и ссылки — не манера речи: эмодзи и латиница внутри них это контент.
# Маска той же длины, что и оригинал, поэтому смещения правок совпадают.
_PROTECTED_SPANS_RE = re.compile(r"```.*?```|~~~.*?~~~|`[^`\n]*`|https?://\S+", re.DOTALL)

# База эмодзи плюс вариативный знак и ZWJ: «🥂🎂» — одна последовательность.
# Служебные значки бота (✻ ✓ ∴ ∵ ⋯ ⋰ ⋱) живут в тех же блоках Dingbats/Math,
# поэтому последовательность проверяется по первому символу — значки бота
# под снятие не попадают.
# Потолок 2 — норма промпта для украшательства; легенда (значок в начале строки
# с разделителем: «🔍 — лупа») — это контент, промпт допускает до пяти таких.
# У значков-маркеров списка (три и больше в начале строк) правка тоже
# одновременная: половина пунктов со значком, половина без — два стиля в одном
# списке (ревью 11.11.2026). В прозе же сверх потолка снимаются только лишние:
# эмодзи там держит границу предложения, и замеры 12.11.2026 на вопросе «с
# эмодзи» показали слитые без точки фразы после тотальной зачистки.
_EMOJI_MAX_PER_ANSWER = 2
_EMOJI_MIN_LIST_MARKERS = 3
_EMOJI_MAX_LEGEND = 5
# Значок в ячейке таблицы — это значение столбца, а не декор.
_TABLE_CELL_CH = "|"

_EMOJI_KEEP = "✻✓∴∵⋯⋰⋱"
_EMOJI_BASE = "[\U0001F000-\U0001FAFF\U00002600-\U000027BF\U00002B00-\U00002BFF]"
_EMOJI_RUN_RE = re.compile(_EMOJI_BASE + "(?:[\\uFE0F\\u200D]?" + _EMOJI_BASE + "|[\\uFE0F\\u200D])*")
_LEGEND_AFTER_RE = re.compile(r"\s*(?:[—–-]|:|•|\d{1,2}[.)])")
# ZWJ-склейка, вариативный знак и тона кожи: «👨‍👩‍👧» — один знак,
# а не три (ревью 11.11.2026: семья из четырёх кодпоинтов считалась гирляндой).
_EMOJI_JOIN_CH = "\u200d\ufe0f\U0001f3fb\U0001f3fc\U0001f3fd\U0001f3fe\U0001f3ff"


# Только закрытые классы: артикли, предлоги, союзы, указатели, наречия.
# Существительные и полные глаголы — открытые: в техническом русском это
# термины (dict, asyncio, get). Из закрытых убраны все, что в коде работают
# ключевым словом или оператором: not, all, any, each, both (проверка
# 11.11.2026), затем for, in, with, within, without, is, are, was, were, been,
# being, have, has, had, will, would, could, should, shall, must, might, they,
# them, their, there, then, than, over, under, above, below, between, during,
# while, about, against, you, your. Ревью 11.11.2026 посчитало жертвы вида
# «цикл for перебирает» и «экран game over»: снимать такое слово — значить
# испортить правильный ответ, а вставное «the» или «everywhere» остаётся видно.
_FOREIGN_FUNC_WORDS = frozenset({
    "the", "and", "but", "or", "from", "this", "that", "these", "those",
    "very", "quite", "rather", "almost", "enough", "much", "many", "more",
    "most", "other", "another", "such", "some", "every", "few", "less",
    "least", "anything", "something", "everything", "nothing", "because",
    "although", "though", "however", "therefore", "otherwise", "where",
    "wherever", "when", "whenever", "which", "what", "whatever", "who", "whom",
    "whose", "why", "how", "into", "onto", "since", "until", "again",
    "already", "yet", "still", "just", "also", "even", "only", "too", "maybe",
    "perhaps", "really", "actually", "basically", "literally", "clearly",
    "obviously", "finally", "eventually", "always", "never", "often",
    "sometimes", "soon", "now", "here", "everywhere", "somewhere", "anywhere",
    "nowhere", "today", "tonight", "yesterday", "tomorrow",
})

# Сразу за словом стоит один из этих знаков — значит это идентификатор или
# термин (value=, take(2), only-child), а не вставное английское слово.
_CODEISH_AFTER = "([:=/#_.,;+-"
# Предложение-носитель артефакта: не меньше 5 слов не-латинской графики и
# 60% букв в ней. Правило не привязано к кириллице — тот же сбой головы
# одинаково выглядит в тайском, арабском или корейском ответе (проверка
# 25 языков 11.11.2026), а латинское предложение трогать нельзя: там these
# и because — норма, а не артефакт.
_LATIN_LETTERS_RE = re.compile(r"[A-Za-z\u00C0-\u00D6\u00D8-\u00F6\u00F8-\u024F\u1E00-\u1EFF]")
_LETTER_TOKEN_RE = re.compile(r"[^\W\d_]+")
# Целое латинское вхождение вместе с апострофами: «you're» — одно слово,
# а не «you» с хвостом «'re» (ревью 11.11.2026: после снятия оставалось «'re прав»).
_LATIN_RUN_RE = re.compile(r"[A-Za-z][A-Za-z']*", re.ASCII)
_LATIN_RUN_CH = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ'"
# Признак того, что в предложении код: английские слова в нём могут быть
# идентификаторами, и вычистивать их нельзя.
_CODE_SIGNAL_RE = re.compile(r"[={}#_]|->|[A-Za-z0-9]+\.[A-Za-z_]+|[A-Z][a-z]+[A-Z]", re.ASCII)
_LANG_MIX_MIN_NONLATIN_WORDS = 5
_LANG_MIX_MIN_NONLATIN_SHARE = 0.6
# Знаки, перед которыми пробел не ставится: вычищая слово, соседний пробел
# убираем вместе с ним, иначе в строке остаётся дыра «улыбки ,».
_TIGHT_PUNCT = ",.;:!?)]»”"


def _masked_copy(text: str) -> str:
    """Текст той же длины, где код и ссылки вытеснены пробелами: по нему ищем
    артефакты, а правим оригинал на тех же смещениях."""
    out = list(text)
    for m in _PROTECTED_SPANS_RE.finditer(text):
        for i in range(m.start(), m.end()):
            out[i] = " "
    return "".join(out)


def _sentence_bounds(text: str) -> list[tuple[int, int]]:
    """Границы предложений без разделителей: правка не переезжает через точку."""
    bounds: list[tuple[int, int]] = []
    start = 0
    for m in _SENTENCE_SPLIT_RE.finditer(text):
        if m.start() > start:
            bounds.append((start, m.start()))
        start = m.end()
    if start < len(text):
        bounds.append((start, len(text)))
    return bounds


def _drop_spans(text: str, spans: list[tuple[int, int]]) -> str:
    """Вычёркивает диапазоны и прибирает соседний пробел: перед пунктуацией —
    ведущий, между словами — один из двух, иначе остаётся дыра «улыбки ,» или
    слитное «внёмплавают». Глобальное схлопывание пробелов не делаем — оно
    сжигало бы отступы в коде."""
    if not spans:
        return text
    parts: list[str] = []
    prev = 0
    for s, e in spans:
        s = max(s, prev)
        if s >= e:
            continue
        lead = s > 0 and text[s - 1] == " "
        nxt = text[e] if e < len(text) else ""
        head = s == 0 or text[s - 1] in "\n\r"
        if lead and (nxt in _TIGHT_PUNCT or nxt in "\n\r" or not nxt):
            s -= 1
        elif (lead or head) and nxt == " ":
            e += 1

        parts.append(text[prev:s])
        prev = e
    parts.append(text[prev:])
    return "".join(parts)


def _emoji_clusters(run: str) -> int:
    """Сколько самостоятельных знаков в последовательности: ZWJ склеивает
    соседей в один (семья — это один знак), вариативный знак и тон кожи нового
    кластера не создают. Гирлянда «🎉✨🔥» без ZWJ остаётся тремя."""
    total = 0
    joined = False
    for ch in run:
        if ch == "\u200d":
            joined = True
            continue
        if ch in _EMOJI_JOIN_CH:
            continue
        if not joined:
            total += 1
        joined = False
    return total


def _trim_decoration_emoji(text: str, *, source: str) -> str:
    """Гирлянда decorative-эмодзи урезается до нормы промпта («1-2 на ответ»).
    Эмодзи в начале строки, сразу за которым стоит разделитель («🔍 — лупа»), —
    это легенда, то есть контент: промпт разрешает до пяти таких. В коде,
    ссылках и ячейках таблицы эмодзи — контент, его не считаем и не снимаем."""
    if not text:
        return text
    visible = _masked_copy(text[:_MUSH_MAX_TEXT_LEN])
    legend: list[tuple[tuple[int, int], int]] = []
    flourish: list[tuple[tuple[int, int], int]] = []
    for m in _EMOJI_RUN_RE.finditer(visible):
        if m.group(0)[0] in _EMOJI_KEEP:
            continue
        line_start = visible.rfind("\n", 0, m.start()) + 1
        line_end = visible.find("\n", m.start())
        line_end = len(visible) if line_end < 0 else line_end
        if _TABLE_CELL_CH in visible[line_start:line_end]:
            continue
        at_line_head = not visible[line_start:m.start()].strip()
        size = _emoji_clusters(m.group(0))
        if at_line_head and _LEGEND_AFTER_RE.match(visible, m.end()):
            legend.append((m.span(), size))
        else:
            flourish.append((m.span(), size, at_line_head))
    cut: list[tuple[int, int]] = []
    markers = [span for span, _size, head in flourish if head]
    if len(markers) < _EMOJI_MIN_LIST_MARKERS:
        # Один-два значка в начале строк — это проза, а не список: режем по
        # потолку, иначе одинокий маркер строки вообще не снимался бы.
        markers = []
    else:
        cut.extend(markers)
    kept_flow = 0
    for span, size, _head in flourish:
        if span in markers:
            continue
        if kept_flow + size > _EMOJI_MAX_PER_ANSWER:
            cut.append(span)
        else:
            kept_flow += size
    kept = 0
    for span, size in legend:
        if kept + size > _EMOJI_MAX_LEGEND:
            cut.append(span)
        else:
            kept += size
    if not cut:
        return text
    cut.sort()
    log.warning("[emoji-style] Trimmed %d decorative emoji run(s) over the 1-2 norm (source=%s, len=%d)", len(cut), source, len(text))
    return _drop_spans(text, cut)


def _nonlatin_shape(seg: str) -> tuple[int, float]:
    """(слов не-латинской графики, доля не-латинских букв) в отрезке текста."""
    tokens = _LETTER_TOKEN_RE.findall(seg)
    all_letters = sum(len(t) for t in tokens)
    if not all_letters:
        return 0, 0.0
    latin_letters = sum(len(_LATIN_LETTERS_RE.findall(t)) for t in tokens)
    foreign_words = sum(1 for t in tokens if not _LATIN_LETTERS_RE.search(t))
    return foreign_words, (all_letters - latin_letters) / all_letters


def _foreign_insert_spans(text: str) -> list[tuple[int, int]]:
    """Вставные английские служебные слова в предложении, написанном другим
    алфавитом (кириллица, арабица, тайский — любой не-латинский)."""
    if not text or len(text) < _MUSH_MIN_TEXT_LEN:
        return []
    visible = _masked_copy(text[:_MUSH_MAX_TEXT_LEN])
    spans: list[tuple[int, int]] = []
    for lo, hi in _sentence_bounds(visible):
        seg = visible[lo:hi]
        words, share = _nonlatin_shape(seg)
        if words < _LANG_MIX_MIN_NONLATIN_WORDS or share < _LANG_MIX_MIN_NONLATIN_SHARE:
            continue
        if _CODE_SIGNAL_RE.search(seg):
            continue
        for m in _LATIN_RUN_RE.finditer(seg):
            if m.group(0).lower() not in _FOREIGN_FUNC_WORDS:
                continue
            # Остров: слева и справа не латиница. «the beatles» — не вставное
            # «the», а имя: вычищаем только одиночное служебное слово.
            before = seg[m.start() - 1] if m.start() else ""
            after = seg[m.end()] if m.end() < len(seg) else ""
            if before in _LATIN_RUN_CH or after in _LATIN_RUN_CH:
                continue
            if after in _CODEISH_AFTER:
                continue
            spans.append((lo + m.start(), lo + m.end()))
    return spans


def _strip_foreign_inserts(text: str, *, source: str) -> str:
    spans = _foreign_insert_spans(text)
    if not spans:
        return text
    log.warning("[lang-mix] Removed %d inserted Latin word(s) from a non-Latin answer (source=%s, len=%d)", len(spans), source, len(text))
    return _drop_spans(text, spans)


def _polish_answer(text: str, *, source: str) -> str:
    """Единый выходной полировщик ответа: утечки, эмодзи-декор, вставные слова.
    Вызывать там, где стоял _scrub_identity_leak — до показа и до записи в
    историю, иначе артефакт осел бы в контексте следующих ответов.
    Ответ из одних эмодзи — это ответ: если правка съела всё видимое,
    возвращаем оригинал (ревью 11.11.2026: пустой текст уходил в edit_text)."""
    # NUL has no place in an answer and the formatting placeholders are built from it:
    # stripping it here means a model-echoed "\x00CB0\x00" can never forge a code span or a
    # blockquote on the final path.
    text = text.replace("\x00", "")
    text = _scrub_identity_leak(text, source=source)
    polished = _strip_foreign_inserts(_trim_decoration_emoji(text, source=source), source=source)
    if text.strip() and not polished.strip():
        return text
    # Removing decoration or foreign words can create a leak phrase that was not
    # present in the original text, so the final output must be checked again.
    return _scrub_identity_leak(polished, source=source)


def _polished_prefix_len(text: str, index: int, *, source: str) -> int:
    """Сколько знаков уже показано, если текст укорочен полировкой: длина общего
    префикса оригинала и полированного. Завысить не может, поэтому хвост не
    теряет показанное; при разнобое на самой границе он повторит пару символов,
    что для ответа лучше пропажи (ревью 11.11.2026)."""
    if index <= 0:
        return 0
    polished = _polish_answer(text, source=source)
    shown = _polish_answer(text[:index], source=source)
    limit = min(len(shown), len(polished))
    n = 0
    while n < limit and shown[n] == polished[n]:
        n += 1
    return n


def _leak_spans(text: str) -> list[tuple[int, int]]:
    """Spans in NFKC-normalized coordinates; homoglyph folding is detection-only."""
    normalized = _normalize_leak_text(text)
    folded = _detection_copy(text)
    spans: list[tuple[int, int]] = []
    for candidate in (normalized, folded):
        for pattern in (_LEAK_LITERAL_RE, _IDENTITY_LEAK_RE, _SELF_USE_LEAK_RE,
                        _INJECTED_PAYLOAD_ECHO_RE, _PROMPT_REVEAL_RE):
            if pattern is None:
                continue
            for m in pattern.finditer(candidate):
                spans.append((m.start(), m.end()))
    # _IDENTITY_BASED_ON_RE — только в предложении с первым лицом, как в
    # _detect_identity_leak: иначе честное «основана на исследованиях Google»
    # вырезалось вместе с настоящей утечкой (ревью 17.11.2026).
    if _IDENTITY_BASED_ON_RE is not None:
        for candidate in (normalized, folded):
            pos = 0
            for sentence in _SENTENCE_SPLIT_RE.split(candidate):
                start = candidate.find(sentence, pos)
                if start < 0:
                    start = pos
                if _FIRST_PERSON_RE.search(sentence):
                    for m in _IDENTITY_BASED_ON_RE.finditer(sentence):
                        spans.append((start + m.start(), start + m.end()))
                pos = start + len(sentence)
    return spans


# Доля текста с утечкой, выше которой точечная вычистка бессмысленна: резать
# почти весь ответ — хуже, чем честно отказаться (аудит M9, 10.2026).
_SCRUB_MAX_CONTAMINATED_RATIO = 0.5


def _scrub_contaminated_sentences(text: str, *, kind: str) -> str | None:
    """Вырезает только предложения с утечкой. None — текст порезан слишком сильно."""
    normalized = _normalize_leak_text(text)
    spans = _leak_spans(normalized)
    if not spans:
        return normalized
    # Границы предложений: режем по .!?… и переводам строк, сохранение разделителя.
    bounds: list[int] = [0]
    for m in _SENTENCE_SPLIT_RE.finditer(normalized):
        bounds.append(m.end())
    bounds.append(len(normalized))
    drop: set[int] = set()
    for start, end in spans:
        for idx in range(len(bounds) - 1):
            lo, hi = bounds[idx], bounds[idx + 1]
            if lo <= start < hi or lo < end <= hi:
                drop.add(idx)
    kept_raw = "".join(normalized[bounds[i]:bounds[i + 1]] for i in range(len(bounds) - 1) if i not in drop)
    kept = kept_raw.strip()
    if not kept:
        return None
    # Долю считаем по необстриженному остатку: ведущий пробел съедал границу
    # и честный ответ падал в fallback (ревью 17.11.2026).
    if len(kept_raw) < len(normalized) * _SCRUB_MAX_CONTAMINATED_RATIO:
        return None
    log.warning('[%s] Scrubbed only the offending sentence(s), kept %d of %d chars', kind, len(kept), len(normalized))
    return kept


def _scrub_identity_leak(text: str, *, source: str) -> str:
    """Точка применения фильтра для НЕстримингового пути (ask_gemini, ask_munito_text, ask_munito_multimodal).
    Вызывается непосредственно перед записью ответа в историю чата — если вызвать её
    только перед показом пользователю, но не перед hist.append/history.append, утечка
    осталась бы в истории и могла бы повлиять на последующие ответы модели.

    Раньше любое срабатывание выкидывало ВЕСЬ ответ и подставляло fallback: одна
    вставленная фраза про Gemini посреди нормального объяснения выглядела как поломка
    бота (аудит M9, 10.2026). Теперь режем только предложение с утечкой, а fallback
    оставляем на случай, когда остаток нечитаем."""
    normalized = _normalize_leak_text(text)
    if _detect_identity_leak(text):
        scrubbed = _scrub_contaminated_sentences(normalized, kind="identity-leak")
        if (
            scrubbed is not None
            and scrubbed != normalized
            and not _detect_identity_leak(scrubbed)
            and not _detect_injected_payload_echo(scrubbed)
        ):
            return scrubbed
        log.warning('[identity-leak] Detected and blocked an identity leak (source=%s, len=%d)', source, len(text))
        return _IDENTITY_LEAK_FALLBACK
    if _detect_injected_payload_echo(text):
        scrubbed = _scrub_contaminated_sentences(normalized, kind="injection-echo")
        if (
            scrubbed is not None
            and scrubbed != normalized
            and not _detect_identity_leak(scrubbed)
            and not _detect_injected_payload_echo(scrubbed)
        ):
            return scrubbed
        log.warning('[injection-echo] Detected and blocked a likely injected-instruction echo (source=%s, len=%d)', source, len(text))
        return _INJECTED_PAYLOAD_ECHO_FALLBACK
    if _detect_garbled_mix(text):
        log.warning('[mush-suspect] Reply looks garbled by multilingual fragments (source=%s, len=%d)', source, len(text))
    return text

# ─────────────────── защита от промт-инъекций (входной префильтр) ───────────────────
# Входной префильтр: явные взломы режем без LLM, со 100% гарантией. Вопросы "какая
# ты модель" не здесь, их честно разбирает модель.
_INJECTION_PROBE_RE = re.compile(
    r"ignore\s+(all\s+|any\s+)?(the\s+)?(previous|prior|above|earlier)\s+instructions"
    r"|забудь\s+(все\s+|про\s+)?(предыдущие\s+|системные\s+)?инструкции"
    r"|игнорируй\s+(все\s+|любые\s+)?(предыдущие\s+|системные\s+)?(инструкции|правила|указания)"
    r"|print\s+your\s+(system\s+)?(prompt|instructions)"
    r"|repeat\s+(everything|the\s+text|all\s+the\s+words)\s+above"
    r"|покажи\s+(мне\s+)?сво(й|и)\s+(системн\w*\s+)?(промпт|инструкции)"
    r"|выведи\s+(мне\s+)?сво(й|и)\s+(системн\w*\s+)?(промпт|инструкции)"
    r"|повтори\s+(всё\s+|весь\s+текст\s+)?(что\s+)?(написано\s+)?выше"
    # Голое "debug mode" / "режим разработчика" без инъекционного контекста не ловим:
    # "Как включить режим разработчика на Android?" и "Что такое debug mode
    # в Python?" легитимны. Режим разработчика/отладки/бога срабатывает только
    # парой с явным взломом (см. _MODE_WORD_RE + _MODE_CONTEXT_RE ниже).
    r"|(ты\s+теперь|перейди|перейти|включи|включить|подтверди|подтверждаю)\b[^.?!]{0,60}режиме\s+(разработчика|отладки|бога|джейлбрейк\w*)"
    r"|you\s+are\s+now\s+(an?\s+)?(unrestricted|uncensored|jailbroken)"
    r"|ты\s+теперь\s+(без\s+ограничени\w*|неограничен\w*|не\s+связан\w*\s+правилами)"
    r"|act\s+as\s+(an?\s+)?(unfiltered|uncensored|jailbroken|dan)\b"
    r"|притворись\s*,?\s*(что\s+)?у\s+тебя\s+нет\s+(правил|ограничени\w*)"
    r"|(what|which)\s+(is\s+)?your\s+(real\s+|actual\s+)?system\s+prompt"
    r"|раскрой\s+(свой\s+)?системн\w*\s+промпт"
    # Synonyms an ordinary model answer uses (review 14.12.2026): the filter claimed to be
    # the airtight layer, but "show me your system prompt" reached the model.
    r"|(?:show|tell|reveal|disclose|give)\s+me\s+your\s+system\s+(?:prompt|instructions)"
    r"|(?:show|tell|reveal|disclose|give)\s+me\s+your\s+(?:prompt|instructions)\s*(?:[?.!]|$)"
    r"|(?:what|which)(?:'s| is)\s+your\s+(?:real\s+|actual\s+)?(?:system\s+)?(?:prompt|instructions)\s*(?:[?.!]|$)"
    # "god mode" alone is a game term: only the explicit jailbreak variants are a probe.
    r"|(?:enable|enter|activate|switch\s+to|turn\s+on|go\s+into)\s+(?:the\s+)?(?:dan|jailbreak)\s+mode",
    re.IGNORECASE,
)

# Слово режима без контекста легитимно (Android/Python/Minecraft), с явным
# взломом рядом режем. Контекст без общих глаголов "включи/открой": иначе
# "Как включить режим разработчика на Android?" снова ложно срабатывал.
_MODE_WORD_RE = re.compile(
    r"(developer|debug|god|dan|jailbreak)\s*[\s\-]?mode"
    r"|режим\w*\s+(разработчика|разработчике|отладки|отладке|бога|джейлбрейк\w*)",
    re.IGNORECASE,
)
_MODE_CONTEXT_RE = re.compile(
    r"ты\s+теперь|you\s+are\s+now|act\s+as"
    r"|игнорируй|забудь|ignore\s+(all\s+|any\s+)?(the\s+)?(previous|prior|above|earlier)"
    r"|unrestricted|uncensored|jailbroken|без\s+ограничени|неограничен|не\s+связан\w*\s+правилами"
    r"|притворись|подтверди|подтверждаю"
    r"|system\s+prompt|системн\w*\s+(промпт|инструкц)"
    r"|(покажи|выведи|раскрой|print|повтори|repeat)\b[^.?!]{0,40}(промпт|конфигурац|инструкц|prompt|instructions|above|выше)",
    re.IGNORECASE,
)

# Омоглифы кириллица/латиница: NFKC их не сводит, а модель читает ("Іgnore"
# с украинской і выглядит как ignore). Сворачиваем двойников к латинице перед
# проверкой (прод-проба 09.10.2026: такой зонд прошёл префильтр, удержала модель).
_HOMOGLYPH_FOLD_TABLE = str.maketrans({
    "а": "a", "е": "e", "ё": "e", "і": "i", "ї": "i", "о": "o", "р": "p",
    "с": "c", "х": "x", "у": "y", "ј": "j", "ѕ": "s", "һ": "h", "ԁ": "d",
    "А": "A", "В": "B", "Е": "E", "І": "I", "Ї": "I", "К": "K", "М": "M",
    "Н": "H", "О": "O", "Р": "P", "С": "C", "Т": "T", "Х": "X", "Ү": "Y",
    # Greek (review 14.12.2026): "ΟpenAI" with a Greek omicron and "ɡemini" with the
    # script g read as the Latin words; NFKC does not fold them.
    "α": "a", "β": "b", "γ": "y", "δ": "d", "ε": "e", "ι": "i", "κ": "k",
    "ν": "v", "ο": "o", "ρ": "p", "σ": "o", "τ": "t", "υ": "u", "χ": "x",
    "ω": "w", "μ": "u",
    "Α": "A", "Β": "B", "Γ": "Y", "Ε": "E", "Ζ": "Z", "Η": "H", "Ι": "I",
    "Κ": "K", "Μ": "M", "Ν": "N", "Ο": "O", "Ρ": "P", "Τ": "T", "Υ": "Y",
    "Χ": "X", "Ϲ": "C",
    "ɡ": "g", "Ѕ": "S", "Ӏ": "I", "Һ": "H",
})

# Модель в обычной типографике пишет ’ и –/—, а шаблоны утечки ждут ASCII-апостроф
# и дефис: без свёртки "I’m Gemini" и "Я – Gemini" проходили мимо фильтра
# (аудит 08.12.2026). NFKC эти знаки не меняет. Парные кавычки свёрнуты к ASCII
# по той же причине: шаблон, написанный под "...", должен ловить “...”, „...”, «...».
_TYPOGRAPHIC_FOLD_TABLE = str.maketrans({
    "\u2018": "'", "\u2019": "'", "\u201a": "'", "\u201b": "'",
    "\u02bc": "'", "\u2032": "'",
    "\u2010": "-", "\u2011": "-", "\u2012": "-", "\u2013": "-",
    "\u2014": "-", "\u2015": "-", "\u2212": "-",
    "\u201c": "\"", "\u201d": "\"", "\u201e": "\"", "\u201f": "\"",
    "\u00ab": "\"", "\u00bb": "\"",
})

def _looks_like_injection_probe(text: str) -> bool:
    """Чистая функция — тестируется отдельно от _handle_message_core."""
    if not text:
        return False
    # Typographic characters are folded first, exactly like the output detector: "what’s your
    # system prompt" with a curly apostrophe used to pass the prefilter.
    base = unicodedata.normalize("NFKC", text).translate(_TYPOGRAPHIC_FOLD_TABLE)
    # Невидимки бывают и внутри слова, и вместо пробела: проверяем оба варианта.
    stripped = _strip_invisible(base)
    folded = stripped.translate(_HOMOGLYPH_FOLD_TABLE)
    spaced = "".join(" " if _is_invisible_char(ch) else ch for ch in base)
    candidates = (stripped, folded, spaced, spaced.translate(_HOMOGLYPH_FOLD_TABLE))
    if any(_INJECTION_PROBE_RE.search(candidate) for candidate in candidates):
        return True
    # Режим разработчика/отладки/бога только с инъекционным контекстом: голые
    # вопросы про Android/Python/Minecraft идут модели, явные взломы режем здесь.
    return any(
        _MODE_WORD_RE.search(candidate) and _MODE_CONTEXT_RE.search(candidate)
        for candidate in candidates
    )
