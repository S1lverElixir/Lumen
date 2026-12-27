from lumen import commands as lumen_commands
"""B0.2 golden: registration order of the Dispatcher handlers.

feed_update is called exactly once in production (lumen/message_core.py) and never in tests, so a
silent reordering of dp registrations is the class of outage a green pytest does NOT catch. This
golden freezes the observed order; changing it must be an explicit, reviewed edit here.
"""


# 2026-12-08, after the settings redesign and the /lang command removal: (kind, callback qualname).
# Order and count are the contract.
GOLDEN = [
    ("msg", "cmd_start"),
    ("msg", "cmd_draw"),
    ("msg", "chat_locked.<locals>._run"),
    ("msg", "chat_locked.<locals>._run"),
    ("msg", "cmd_stop"),
    ("msg", "cmd_stop_icon"),
    ("msg", "cmd_settings"),
    ("msg", "cmd_logs"),
    ("msg", "cmd_stats"),
    ("msg", "cmd_selftest"),
    ("msg", "cmd_ban"),
    ("msg", "cmd_unban"),
    ("msg", "cmd_banlist"),
    ("msg", "handle_message"),
    ("cb", "handle_draw_more_callback"),
    ("cb", "handle_stop_callback"),
    ("cb", "handle_lang_moved_callback"),
    ("cb", "handle_settings_callback"),
    ("cb", "handle_pick_callback"),
]


def _observed():
    import bot
    out = []
    for kind, lst in (("msg", bot.dp.message.handlers), ("cb", bot.dp.callback_query.handlers)):
        for h in lst:
            out.append((kind, getattr(h.callback, "__qualname__", repr(h.callback))))
    return out


def test_registration_order_matches_golden():
    assert _observed() == GOLDEN, "dp handler order changed; update the golden only deliberately"


def test_command_resolution_is_first_match():
    # /start must resolve to cmd_start (first message handler wins), mirroring test_bot_commands.
    import asyncio
    import datetime
    from aiogram import Bot
    from aiogram.types import Chat as TgChat
    from aiogram.types import Message as TgMessage
    import bot
    real = Bot(token="123456:" + "x" * 35)
    message = TgMessage(
        message_id=1, date=datetime.datetime.now(),
        chat=TgChat(id=999812, type="private"), text="/start",
    )
    resolved = None
    for handler in bot.dp.message.handlers:
        if asyncio.run(handler.check(message, bot=real))[0]:
            resolved = handler.callback
            break
    asyncio.run(real.session.close())
    assert resolved is lumen_commands.cmd_start


def test_stop_icon_resolves_to_its_handler_in_dm():
    import asyncio
    import datetime
    from aiogram import Bot
    from aiogram.types import Chat as TgChat
    from aiogram.types import Message as TgMessage
    from lumen import streaming as lumen_streaming
    import bot

    real = Bot(token="123456:" + "x" * 35)

    def resolve(text):
        message = TgMessage(
            message_id=1, date=datetime.datetime.now(),
            chat=TgChat(id=999814, type="private"), text=text,
        )
        for handler in bot.dp.message.handlers:
            if asyncio.run(handler.check(message, bot=real))[0]:
                return handler.callback
        return None

    try:
        assert resolve(lumen_streaming.STOP_KEYBOARD_ICON) is lumen_commands.cmd_stop_icon
        assert resolve(lumen_streaming.STOP_KEYBOARD_ICON + "\ufe0f") is lumen_commands.cmd_stop_icon
        # A normal message that merely starts with the square must reach the model, not be swallowed.
        assert resolve(lumen_streaming.STOP_KEYBOARD_ICON + " привет") is not lumen_commands.cmd_stop_icon
        # Groups use the inline button on the bubble, so a typed square there is an
        # ordinary message and must not resolve to the DM icon handler.
        for chat_type in ("group", "supergroup"):
            group_message = TgMessage(
                message_id=2, date=datetime.datetime.now(),
                chat=TgChat(id=-999814, type=chat_type), text=lumen_streaming.STOP_KEYBOARD_ICON,
            )
            resolved_group = None
            for handler in bot.dp.message.handlers:
                if asyncio.run(handler.check(group_message, bot=real))[0]:
                    resolved_group = handler.callback
                    break
            assert resolved_group is not lumen_commands.cmd_stop_icon
    finally:
        asyncio.run(real.session.close())


def test_settings_command_resolves_to_its_own_handler():
    # /settings is intentionally not wrapped in chat_locked: consent lives outside chat state.
    import asyncio
    import datetime
    from aiogram import Bot
    from aiogram.types import Chat as TgChat
    from aiogram.types import Message as TgMessage
    import bot
    real = Bot(token="123456:" + "x" * 35)
    message = TgMessage(
        message_id=1, date=datetime.datetime.now(),
        chat=TgChat(id=999813, type="private"), text="/settings",
    )
    resolved = None
    for handler in bot.dp.message.handlers:
        if asyncio.run(handler.check(message, bot=real))[0]:
            resolved = handler.callback
            break
    asyncio.run(real.session.close())
    assert resolved is lumen_commands.cmd_settings
