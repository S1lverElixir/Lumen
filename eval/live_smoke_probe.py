"""Live run through the test bot (TEST_BOT_TARGET): measure streaming smoothness and search.

A response edit frame is an edited_message: the number of edits, pauses between them, and character growth
show whether typing is smooth or jerky. Output goes to a UTF-8 file
rather than the console: the Windows console in cp1251 cannot handle ✻ and Cyrillic.

Run:  python eval/live_smoke_probe.py
The token is read from .env (TEST_BOT_TOKEN) and never printed. The production bot @LumenAI_bot
cannot be a target: the probe would write to real people (review 17.11.2026).
"""
import json
import os
import re
import sys
import time
import urllib.request

OUT = os.path.join(os.environ.get("TEMP", "/tmp"), "live_smoke_probe.json")


def _token():
    env_token = os.environ.get("TEST_BOT_TOKEN", "").strip()
    if env_token:
        return env_token
    for root in (os.getcwd(), os.path.expanduser("~")):
        p = os.path.join(root, ".env")
        if not os.path.exists(p):
            continue
        with open(p, encoding="utf-8", errors="ignore") as fh:
            for line in fh:
                m = re.match(r"\s*TEST_BOT_TOKEN\s*=\s*(\S+)", line)
                if m:
                    return m.group(1).strip().strip('"').strip("'")
    raise SystemExit("TEST_BOT_TOKEN not found in .env")


TOKEN = _token()
API = "https://api.telegram.org/bot{}/{}"
def _test_target() -> str:
    """Test bot only: an empty or production address stops the run before any request."""
    target = os.environ.get("TEST_BOT_TARGET", "").strip()
    if not target:
        raise SystemExit("TEST_BOT_TARGET не задан: нужен @тестового бота, прод не адресат")
    if target.lstrip("@").lower() == "lumenai_bot":
        raise SystemExit("TEST_BOT_TARGET указывает на прод-бота @LumenAI_bot — прогон остановлен")
    return target


TARGET = _test_target()


def call(method, **params):
    req = urllib.request.Request(
        API.format(TOKEN, method),
        data=json.dumps(params).encode(),
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.loads(resp.read().decode())


def drain(offset):
    """All fresh updates: return (new offset, event list)."""
    events = []
    while True:
        out = call("getUpdates", offset=offset, limit=100,
                   allowed_updates=["message", "edited_message", "channel_post", "edited_channel_post"])
        res = out.get("result", [])
        if not res:
            return offset, events
        for upd in res:
            offset = max(offset, upd["update_id"] + 1)
            for key in ("edited_message", "message"):
                msg = upd.get(key)
                if not msg:
                    continue
                text = msg.get("text") or ""
                if not text and msg.get("rich_message"):
                    text = " ".join(str(b.get("text") or "") for b in msg["rich_message"].get("blocks", []))
                events.append({
                    "kind": key,
                    "message_id": msg.get("message_id"),
                    "chat_id": msg.get("chat", {}).get("id"),
                    "at": round(time.time(), 2),
                    "len": len(text),
                    "text": text,
                    "photo": bool(msg.get("photo")),
                })
        if len(res) < 100:
            return offset, events


def ask(offset, question, *, wait_sec=180):
    sent = call("sendMessage", chat_id=TARGET, text=question)
    if not sent.get("ok"):
        raise SystemExit(f"sendMessage failed: {sent.get('description')}")
    target_chat_id = ((sent.get("result") or {}).get("chat") or {}).get("id")
    started = time.time()
    events = []
    while time.time() - started < wait_sec:
        offset, new = drain(offset)
        if target_chat_id is not None:
            new = [event for event in new if event.get("chat_id") == target_chat_id]
        events += new
        time.sleep(0.7)
        if events and time.time() - started > 12 and events[-1]["kind"] == "message" and not events[-1]["photo"]:
            if len(events) > 1 and time.time() - started > 20:
                break
    return offset, question, events


def summarize(label, events):
    edits = [e for e in events if e["kind"] == "edited_message"]
    fresh = [e for e in events if e["kind"] == "message"]
    by_msg = {}
    for e in edits + fresh:
        by_msg.setdefault((e.get("chat_id"), e["message_id"]), []).append(e)
    lines = [f"=== {label}: событий {len(events)}, сообщений {len(by_msg)} ==="]
    for (chat_id, mid), seq in sorted(by_msg.items(), key=lambda item: (item[0][0] or 0, item[0][1] or 0)):
        seq.sort(key=lambda x: x["at"])
        lines.append(f"#{mid} (chat {chat_id}) кадров {len(seq)} (edit={sum(1 for s in seq if s['kind']=='edited_message')}) "
                     f"долгий_хвост={round(seq[-1]['at']-seq[0]['at'],1)}s фото={any(s['photo'] for s in seq)}")
        if len(seq) > 1:
            gaps = [round(seq[i + 1]["at"] - seq[i]["at"], 2) for i in range(len(seq) - 1)]
            grows = [seq[i + 1]["len"] - seq[i]["len"] for i in range(len(seq) - 1)]
            lines.append("   интервалы,c: " + str(gaps))
            lines.append("   прирост,симв: " + str(grows))
        lines.append("   финал: " + seq[-1]["text"][:600].replace("\n", " ⏎ "))
    return "\n".join(lines), by_msg


def main():
    questions = sys.argv[1:] or [
        "Привет! Подскажи, пожалуйста, кто сейчас возглавляет Центральный банк России и какая ключевая ставка?",
        "А кто был на этой должности до неё?",
    ]
    # Drain the tail of old updates using its own offset: otherwise an old answer
    # is counted as a new question (pitfall 11.11.2026).
    offset, backlog = drain(0)
    print(f"[probe] backlog drained: {len(backlog)}")
    report = {"backlog": len(backlog)}
    for q in questions:
        offset, q, events = ask(offset, q)
        text, by_msg = summarize(q, events)
        print(text)
        report[q] = {"events": events}
        with open(OUT, "w", encoding="utf-8") as fh:
            json.dump(report, fh, ensure_ascii=False, indent=1)
    print(f"[probe] полная расшифровка: {OUT}")


if __name__ == "__main__":
    main()
