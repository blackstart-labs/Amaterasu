"""Secret settings: shown to the owner, hidden from sudo users and groups."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

OWNER, SUDO, GROUP = 11, 22, -10033


@pytest.fixture
def settings(monkeypatch):
    from bot.core.tg_client import TgClient

    bot = SimpleNamespace(add_handler=lambda *a, **k: a, send_document=AsyncMock())
    monkeypatch.setattr(TgClient, "bot", bot)
    from bot.modules import bot_settings

    monkeypatch.setattr(bot_settings.Config, "OWNER_ID", OWNER)
    monkeypatch.setattr(bot_settings.Config, "JD_PASS", "s3cret&")
    monkeypatch.setattr(bot_settings, "edit_message", AsyncMock())
    monkeypatch.setattr(bot_settings, "send_file", AsyncMock())
    return bot_settings


@pytest.mark.parametrize("edit_type", ["editvar", "botvar"])
@pytest.mark.parametrize("chat, shown", [(OWNER, True), (SUDO, False), (GROUP, False)])
async def test_details_page_shows_secrets_only_in_the_owner_pm(
    settings, chat, shown, edit_type
):
    message = SimpleNamespace(chat=SimpleNamespace(id=chat))
    await settings.update_buttons(message, "JD_PASS", edit_type)
    text = settings.edit_message.await_args.args[1]
    assert ("s3cret&amp;" in text) is shown
    assert ("&lt;hidden&gt;" in text) is not shown


async def _press_view(settings, user):
    query = SimpleNamespace(
        from_user=SimpleNamespace(id=user),
        message=SimpleNamespace(chat=SimpleNamespace(id=GROUP)),
        answer=AsyncMock(),
    )
    await settings.show_var_value.__wrapped__(None, query, "JD_PASS")
    return query.answer.await_args


async def test_view_value_popup_is_for_the_owner(settings):
    assert (await _press_view(settings, OWNER)).args[0] == "s3cret&"
    assert (await _press_view(settings, SUDO)).args[0] == "<hidden>"


async def test_long_secret_goes_to_the_owner_pm_not_the_group(settings, monkeypatch):
    from bot.core.tg_client import TgClient

    monkeypatch.setattr(settings.Config, "JD_PASS", "x" * 5000)
    await _press_view(settings, OWNER)
    assert TgClient.bot.send_document.await_args.args[0] == OWNER
    settings.send_file.assert_not_awaited()

    message = SimpleNamespace(chat=SimpleNamespace(id=OWNER))
    await settings.update_buttons(message, "JD_PASS", "editvar")
    assert "x" * 5000 in settings.edit_message.await_args.args[1]


@pytest.mark.parametrize(
    "data",
    [
        "botset editvar OWNER_ID edit",
        "botset botvar_edit OWNER_ID",
        "botset resetvar OWNER_ID",
        "botset boolvar OWNER_ID on",
        "botset toggleonoff DATABASE_URL on",
        "botset editvar UPSTREAM_REPO edit",
        "botset push bot/__main__.py",
    ],
)
async def test_sudo_cannot_change_who_controls_the_bot(settings, monkeypatch, data):
    changed = AsyncMock()
    for name in ("event_handler", "update_buttons", "toggle_bool_var", "toggle_onoff_var"):
        monkeypatch.setattr(settings, name, changed)
    query = SimpleNamespace(
        data=data,
        from_user=SimpleNamespace(id=SUDO),
        message=SimpleNamespace(chat=SimpleNamespace(id=SUDO)),
        answer=AsyncMock(),
    )
    await settings.edit_bot_settings.__wrapped__(None, query)
    assert "Only the owner" in query.answer.await_args.args[0]
    changed.assert_not_awaited()
    assert not settings._needs_owner("botset editvar OWNER_ID".split(), "view")
    assert not settings._needs_owner("botset editvar BASE_URL edit".split(), "edit")


@pytest.mark.parametrize("name", ["config.py", "bot/__main__.py", "../cookies.txt"])
async def test_sudo_cannot_replace_config_or_code(settings, monkeypatch, tmp_path, name):
    monkeypatch.chdir(tmp_path)
    say = AsyncMock()
    monkeypatch.setattr(settings, "send_message", say)
    for text, document in (
        (f"{name}\nOWNER_ID = 22", None),
        (None, SimpleNamespace(file_name=name)),
    ):
        message = SimpleNamespace(
            chat=SimpleNamespace(id=SUDO),
            from_user=SimpleNamespace(id=SUDO),
            text=text,
            document=document,
            media=document,
            download=AsyncMock(),
        )
        await settings.update_private_file.__wrapped__(
            None, message, message, "private", True
        )
        message.download.assert_not_awaited()
    assert say.await_count == 2 and not list(tmp_path.iterdir())
