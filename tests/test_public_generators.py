"""/tokengen and /sessiongen work for any Telegram user, in private chat only."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from pyrogram.enums import ChatType

STRANGER = 987654321


@pytest.fixture
def modules(monkeypatch):
    from bot.core.tg_client import TgClient

    monkeypatch.setattr(TgClient, "bot", SimpleNamespace(add_handler=lambda *a, **k: a))
    from bot.modules import gen_pyro_sess, token_generator

    return SimpleNamespace(
        token_generator=token_generator, gen_pyro_string=gen_pyro_sess
    )


def test_generator_handlers_accept_an_unauthorized_user(monkeypatch, modules):
    from bot import user_data
    from bot.core import handlers
    from bot.core.config_manager import Config
    from bot.core.tg_client import TgClient
    from bot.helper.telegram_helper.bot_commands import BotCommands

    found = {}

    def add_handler(handler, group=0):
        found[handler.callback.__name__] = handler

    monkeypatch.setattr(TgClient, "bot", SimpleNamespace(add_handler=add_handler))
    monkeypatch.setattr(Config, "SET_COMMANDS", False)
    asyncio.run(handlers.add_handlers())

    def allowed(name, command):
        command = command[0] if isinstance(command, list) else command
        user = SimpleNamespace(id=STRANGER, is_self=False)
        message = SimpleNamespace(
            text=f"/{command}",
            caption=None,
            from_user=user,
            sender_chat=None,
            chat=SimpleNamespace(id=STRANGER, type=ChatType.PRIVATE),
        )
        client = SimpleNamespace(me=SimpleNamespace(username="bot"), username="bot")
        return bool(asyncio.run(found[name].filters(client, message)))

    assert allowed("token_generator", BotCommands.TokenGenCommand)
    assert allowed("gen_pyro_string", BotCommands.GenPyroSessCommand)
    # The other user commands stay closed.
    assert not allowed("speedtest", BotCommands.SpeedTestCommand)
    # A ban still counts.
    monkeypatch.setitem(user_data, STRANGER, {"BLACKLIST": True})
    assert not allowed("token_generator", BotCommands.TokenGenCommand)
    assert not allowed("gen_pyro_string", BotCommands.GenPyroSessCommand)


@pytest.mark.parametrize("name", ["token_generator", "gen_pyro_string"])
def test_generator_never_posts_the_private_link_in_a_group(name, monkeypatch, modules):
    from bot.core.config_manager import Config

    module = getattr(modules, name)
    # bot.modules re-exports the function under the same name as its module.
    func = module if callable(module) else getattr(module, name)
    func = getattr(func, "__wrapped__", func)
    send = AsyncMock()
    monkeypatch.setitem(func.__globals__, "send_message", send)
    monkeypatch.setitem(func.__globals__, "get_web_secret", lambda: "secret")
    monkeypatch.setattr(Config, "BASE_URL", "https://bot.example")
    monkeypatch.setattr(Config, "DATABASE_URL", "mongodb://x")

    def message(kind):
        return SimpleNamespace(
            chat=SimpleNamespace(type=kind), from_user=SimpleNamespace(id=STRANGER)
        )

    asyncio.run(func(None, message(ChatType.SUPERGROUP)))
    assert "private chat" in send.await_args.args[1] and len(send.await_args.args) == 2
    asyncio.run(func(None, message(ChatType.PRIVATE)))
    url = send.await_args.args[2].inline_keyboard[0][0].url
    assert f"user_id={STRANGER}" in url
