"""Regression tests for the 2026-12-29 bug-hunt round."""
from __future__ import annotations

from types import SimpleNamespace

import bot
from lumen import message_core


def test_non_command_slash_caption_does_not_poison_album():
    mgid = "album-round9-slash-path"
    msg = SimpleNamespace(
        media_group_id=mgid, caption="/etc/hosts is wrong, help please", text=None,
    )
    try:
        bot._poison_command_album(msg)
        assert message_core._take_poisoned_media_group(mgid) is False
    finally:
        message_core._take_poisoned_media_group(mgid)

    draw_mgid = "album-round9-draw-command"
    draw = SimpleNamespace(media_group_id=draw_mgid, caption="/draw a cat", text=None)
    try:
        bot._poison_command_album(draw)
        assert message_core._take_poisoned_media_group(draw_mgid) is True
    finally:
        message_core._take_poisoned_media_group(draw_mgid)
