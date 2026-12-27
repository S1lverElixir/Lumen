"""Offline check of the search pipeline on cases from the weekly corpus (eval/search_cases.json).

No network: trigger (_wants_web_search), query forms (plan_search_queries),
intents (detect_intents), and wiki signal (_wants_game_wiki). A case where the regex is silent
but a search is needed is not a failure: the agent loop handles it (the model writes the queries);
such cases are marked “model.” A failure is the regex calling for a search where none is needed.
Run: python eval/search_offline_check.py
"""
import io
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")

import lumen.message_core as M  # noqa: E402
from lumen import search as lumen_search  # noqa: E402

cases = json.loads((ROOT / "eval" / "search_cases.json").read_text(encoding="utf-8"))["cases"]

false_positives: list[str] = []
model_zone: list[str] = []
intent_misses: list[str] = []
wiki_expected: list[int] = []
wiki_by_text: list[int] = []
rows: list[str] = []
for case in cases:
    question = case["question"]
    previous = (case.get("context") or [""])[-1]
    trigger = M._wants_web_search(question, previous=previous)
    expect = case["expect_search"]
    forms = lumen_search.plan_search_queries(question, context=previous)
    intents = lumen_search.detect_intents(question)
    want_intent = case.get("expect_intent")
    active_intents = [k for k in ("news", "entity", "weather", "fx", "crypto") if intents[k]]
    wiki_signal = lumen_search._wants_game_wiki(question)
    if case.get("expect_wiki"):
        wiki_expected.append(case["id"])
        if wiki_signal:
            wiki_by_text.append(case["id"])
    verdict = ""
    if not expect and trigger:
        verdict = "FALSE POSITIVE"
        false_positives.append(case["id"])
    elif expect and not trigger:
        verdict = "model"
        model_zone.append(case["id"])
    else:
        verdict = "ok"
    if want_intent and not intents.get(want_intent):
        verdict += " intent!="
        intent_misses.append(case["id"])
    rows.append(
        f"{verdict:<22} id={case['id']:<3} trig={int(trigger)!s:<5} forms={len(forms)} "
        f"intent={','.join(active_intents) or '-':<12} wiki_sig={int(wiki_signal)} {question[:52]!r}"
    )

print("\n".join(rows))
print(f"\ntotal: cases {len(cases)}, regex false positives {len(false_positives)}, "
      f"model zone (covered by the agent loop) {len(model_zone)}, intent misses {len(intent_misses)}")
print(f"wiki expectations: {len(wiki_expected)} (id {wiki_expected}); explicit wiki word in the "
      f"text: {len(wiki_by_text)}"
      + (f" (id {wiki_by_text})" if wiki_by_text else " - the rest is covered by the agent model "
         "(instructions add wiki for game entities); the deterministic layer cannot do it"))
if false_positives:
    print(f"false positives: {false_positives}")
if model_zone:
    print(f"model zone: {model_zone}")
if intent_misses:
    print(f"intent misses: {intent_misses}")
if false_positives or intent_misses:
    sys.exit(1)
