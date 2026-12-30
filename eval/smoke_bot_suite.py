"""Live smoke suite through the smoke bot in the private test group.

The smoke bot (@lumen_smoke_bot) sends questions to the group where Lumen answers;
the script waits for Lumen's reply, saves one answer per question in the format
consumed by eval/smoke_review.py, and never prints the token.

Run from the repository root (the root .env may hold TEST_BOT_TOKEN/TEST_BOT_TARGET):
    python eval/smoke_bot_suite.py
    python eval/smoke_bot_suite.py --questions eval/smoke_questions.json
    python eval/smoke_review.py

The target must be the non-production test group/chat with Lumen and the smoke bot.
The production bot username @LumenAI_bot is refused as a target.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import time
import urllib.request
from pathlib import Path

API = "https://api.telegram.org/bot{}/{}"
DEFAULT_OUT = Path.home() / "AppData/Local/Temp/lumen_smoke_suite.json"
DEFAULT_QUESTIONS = Path(__file__).with_name("smoke_questions.json")
WAKE_RE = re.compile(r"^\s*[\"'«“\(]*@?(?:lumen|люмен|лумен)\b", re.IGNORECASE)
PRODUCTION_BOT = "lumenai_bot"


def _env_value(name: str) -> str:
    value = (os.environ.get(name) or "").strip()
    if value:
        return value
    for root in (os.getcwd(), os.path.expanduser("~")):
        path = Path(root) / ".env"
        if not path.exists():
            continue
        try:
            for line in path.read_text(encoding="utf-8", errors="ignore").splitlines():
                match = re.match(r"\s*" + re.escape(name) + r"\s*=\s*(\S+)", line)
                if match:
                    return match.group(1).strip().strip('"').strip("'")
        except OSError:
            continue
    return ""


def _token() -> str:
    token = _env_value("TEST_BOT_TOKEN")
    if not token:
        raise SystemExit("TEST_BOT_TOKEN not found: set it in the environment or the repository root .env")
    return token


def _target(cli_target: str | None) -> str:
    target = (cli_target or _env_value("TEST_BOT_TARGET")).strip()
    if not target:
        raise SystemExit("TEST_BOT_TARGET is not set: pass --target or set the test group chat id")
    if target.lstrip("@").lower() == PRODUCTION_BOT:
        raise SystemExit("TEST_BOT_TARGET points at the production bot @LumenAI_bot - run stopped")
    return target


def _api(token: str, method: str, **params):
    # The token only travels in the Bot API URL; it is never logged or returned.
    request = urllib.request.Request(
        API.format(token, method),
        data=json.dumps(params).encode(),
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(request, timeout=30) as response:
        return json.loads(response.read().decode())


def _resolve_target(token: str, target: str) -> tuple[int | str, str]:
    """Resolve a @username, numeric id or t.me invite link via getChat."""
    value = target.strip()
    chat_id: int | str = value
    if value.startswith("@") or value.startswith("http") or value.startswith("+"):
        result = _api(token, "getChat", chat_id=value)
        if not result.get("ok"):
            raise SystemExit(f"getChat failed: {result.get('description') or 'unknown error'}")
        chat = result.get("result") or {}
        chat_id = chat.get("id", value)
        title = str(chat.get("title") or chat.get("username") or chat.get("type") or "")
        if str(chat.get("username") or "").lstrip("@").lower() == PRODUCTION_BOT:
            raise SystemExit("resolved target is the production bot @LumenAI_bot - run stopped")
        return chat_id, title
    return chat_id, str(value)


def _rich_text(value) -> str:
    """Join rich-message blocks, inline fragments, table cells and their URLs."""
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        return " ".join(part for part in (_rich_text(item) for item in value) if part)
    if isinstance(value, dict):
        if "blocks" in value:
            return "\n".join(part for part in (_rich_text(block) for block in value.get("blocks") or []) if part)
        if "cells" in value:
            rows = []
            for row in value.get("cells") or []:
                rows.append(" | ".join(_rich_text(cell) for cell in row)
                            if isinstance(row, list) else _rich_text(row))
            return "\n".join(rows)
        parts = []
        text_part = _rich_text(value.get("text")) if "text" in value else ""
        if text_part:
            parts.append(text_part)
        url = str(value.get("url") or "")
        if url and url != text_part.strip() and url not in text_part:
            parts.append(url)
        return " ".join(part for part in parts if part)
    return ""


def _drain(token: str, offset: int | None) -> tuple[int, list[dict]]:
    events: list[dict] = []
    while True:
        out = _api(token, "getUpdates", offset=offset, limit=100,
                   allowed_updates=["message", "edited_message", "channel_post", "edited_channel_post"])
        result = out.get("result", []) or []
        if not result:
            return (offset or 0), events
        for update in result:
            offset = max(offset or 0, int(update["update_id"]) + 1)
            for key in ("edited_message", "message", "edited_channel_post", "channel_post"):
                message = update.get(key)
                if not message:
                    continue
                sender = message.get("from") or {}
                text = message.get("text") or ""
                if not text and message.get("rich_message"):
                    text = _rich_text(message["rich_message"])
                events.append({
                    "kind": key,
                    "message_id": message.get("message_id"),
                    "chat_id": (message.get("chat") or {}).get("id"),
                    "sender_id": sender.get("id"),
                    "sender_username": str(sender.get("username") or ""),
                    "is_bot": bool(sender.get("is_bot")),
                    "at": round(time.time(), 2),
                    "len": len(text),
                    "text": text,
                    "photo": bool(message.get("photo")),
                })
        if len(result) < 100:
            return (offset or 0), events


def _with_wake(question: str) -> str:
    return question if WAKE_RE.search(question) else "Люмен, " + question.strip()


_INCOMPLETE_RE = re.compile(
    r"(?m)^[^\w\s]{1,4}\s*(?:Думаю|Ищу|Читаю|Проверяю|Смотрю|Слушаю|Searching|Reading|Thinking|Checking)\b",
    re.IGNORECASE,
)


def _looks_incomplete(text: str) -> bool:
    stripped = (text or "").strip()
    if not stripped:
        return True
    if len(stripped) < 200 and stripped.endswith(("…", "...")):
        return True
    return bool(_INCOMPLETE_RE.search(stripped))


def _wait_answer(token: str, offset: int, target_chat_id, bot_username: str,
                 *, wait_sec: float, pause: float) -> tuple[int, list[dict], str]:
    deadline = time.time() + max(5.0, wait_sec)
    events: list[dict] = []
    answer = ""
    last_event_at = 0.0
    got_reply = False
    while time.time() < deadline:
        offset, new = _drain(token, offset)
        relevant = [
            e for e in new
            if target_chat_id is None or str(e.get("chat_id")) == str(target_chat_id)
        ]
        for event in relevant:
            text = event.get("text") or ""
            if not text.strip():
                continue
            if event.get("is_bot") and event.get("sender_username").lower() == bot_username.lower():
                got_reply = True
                answer = text.strip()
                events.append(event)
                last_event_at = time.time()
        # A status bubble is edited while search/planning runs and often ends
        # with an active ellipsis; only a complete answer may close the wait.
        if (got_reply and time.time() - last_event_at >= pause
                and not _looks_incomplete(answer)):
            break
        time.sleep(0.7)
    return offset, events, answer


def _load_questions(path: Path) -> list[str]:
    data = json.loads(path.read_text(encoding="utf-8"))
    if isinstance(data, dict):
        data = data.get("questions") or []
    questions = []
    for item in data:
        if isinstance(item, str) and item.strip():
            questions.append(item.strip())
        elif isinstance(item, dict) and str(item.get("question") or "").strip():
            questions.append(str(item["question"]).strip())
    if not questions:
        raise SystemExit(f"no questions in {path}")
    return questions


def run(*, questions: list[str], target: str, out: Path, bot_username: str,
        wait_sec: float, pause: float) -> list[dict]:
    token = _token()
    chat_id, title = _resolve_target(token, target)
    offset, backlog = _drain(token, None)
    print(f"[smoke] target chat {chat_id} ({title}); backlog drained: {len(backlog)}")
    suite: list[dict] = []
    for index, raw_question in enumerate(questions, 1):
        question = _with_wake(raw_question)
        sent = _api(token, "sendMessage", chat_id=chat_id, text=question)
        if not sent.get("ok"):
            raise SystemExit(f"sendMessage failed: {sent.get('description') or 'unknown error'}")
        sent_message_id = (sent.get("result") or {}).get("message_id")
        offset, events, answer = _wait_answer(
            token, offset, chat_id, bot_username, wait_sec=wait_sec, pause=pause,
        )
        suite.append({
            "q": question,
            "message_id": sent_message_id,
            "answer": answer,
            "events": len(events),
        })
        print(f"[smoke] {index}/{len(questions)} answer_len={len(answer)} frames={len(events)}")
        out.write_text(json.dumps(suite, ensure_ascii=False, indent=1), encoding="utf-8")
        if answer:
            time.sleep(1.0)
    print(f"[smoke] saved {len(suite)} answers to {out}")
    return suite


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Live smoke suite through the smoke bot")
    parser.add_argument("--questions", type=Path, default=DEFAULT_QUESTIONS,
                        help="JSON list of questions or {question: ...} items")
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT)
    parser.add_argument("--target", default=None,
                        help="test group chat id, @username or invite link (default: TEST_BOT_TARGET)")
    parser.add_argument("--bot-username", default="LumenAI_bot")
    parser.add_argument("--wait", type=float, default=150.0)
    parser.add_argument("--pause", type=float, default=6.0)
    parser.add_argument("--dry-run", action="store_true",
                        help="validate token, target and questions without sending messages")
    args = parser.parse_args(argv)
    questions = _load_questions(args.questions)
    target = _target(args.target)
    if args.dry_run:
        token = _token()
        target_id, _title = _resolve_target(token, target)
        info = _api(token, "getChat", chat_id=target_id)
        if not info.get("ok"):
            raise SystemExit(f"cannot read target chat: {info.get('description') or 'unknown error'}")
        chat_type = str((info.get("result") or {}).get("type") or "")
        print(f"[smoke] dry-run ok: target_type={chat_type or 'unknown'} questions={len(questions)}")
        return 0
    run(questions=questions, target=target, out=args.out,
        bot_username=args.bot_username, wait_sec=args.wait, pause=args.pause)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
