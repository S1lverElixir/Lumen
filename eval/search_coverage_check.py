"""Offline coverage for search triggers, comparison parsing and official-site detection.

No network and no keys: this checks the deterministic layer that decides whether
to search, which objects a comparison has, and which manufacturer domains a
question targets. Live quality is a separate smoke test.
Run: python eval/search_coverage_check.py
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from lumen import message_core as M  # noqa: E402
from lumen import search as S  # noqa: E402

# (question, must_search, comparison_objects, official_domain, intent)
CASES = [
    ("сравни фифайн аш9 и хатор хайперпанк 3х", True, 2, "hator.com", None),
    ("сравни ASUS ROG Zephyrus G14 и Lenovo Legion Slim 5", True, 2, "asus.com", None),
    ("что лучше iPhone 17 Pro или Samsung Galaxy S26 Ultra", True, 2, "apple.com", None),
    ("сравни JBL Wave Beam и OPPO Enco Air 4", True, 2, "jbl.com", None),
    ("сравни RTX 5070 и RX 9070 XT по цене", True, 2, None, None),
    ("сколько стоит Hollow Knight Silksong в Steam", True, 0, None, "game"),
    ("найди видеообзор HATOR Hyperpunk 3X", True, 0, "hator.com", "video"),
    ("почему Python выдаёт RuntimeError event loop is closed", True, 0, None, "code"),
    ("какая сейчас версия Blender", True, 0, None, None),
    ("во сколько завтра рассвет в Минске", True, 0, None, "weather"),
    ("курс евро к рублю сегодня", True, 0, None, "fx"),
    ("что нового в Беларуси за сегодня", True, 0, None, "news"),
    ("кто сейчас канцлер Германии", True, 0, None, None),
    ("объясни причины Ялтинской конференции", False, 0, None, None),
    ("сравни python и java по синтаксису", False, 2, None, None),
    ("привет, как дела", False, 0, None, None),
    ("спасибо, понял", False, 0, None, None),
    ("красивый закат над морем", False, 0, None, None),
    ("Сегодня самый обычный день", False, 0, None, None),
    ("нарисуй кота в шляпе", False, 0, None, None),
    ("Sony и Microsoft", False, 0, "sony.com", None),
]


def main() -> int:
    failed = 0
    for question, must_search, objects, domain, intent in CASES:
        search = M._wants_web_search(question)
        got_objects = len(S.comparison_objects(question))
        _form, domains = S.official_search_form(question)
        intents = S.detect_intents(question)
        ok = (
            search is must_search
            and got_objects == objects
            and (domain is None or domain in domains)
            and (intent is None or bool(intents.get(intent)))
        )
        failed += int(not ok)
        print(
            f"{'OK  ' if ok else 'FAIL'} search={int(search)} cmp={got_objects} "
            f"domains={','.join(domains) or '-'} intent={intent or '-'} «{question}»"
        )
    print(f"\nИтого: {len(CASES) - failed}/{len(CASES)}")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
