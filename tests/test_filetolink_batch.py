from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from pyrogram.errors import FloodWait

from bot.core.config_manager import Config
from bot.helper.ext_utils import go_bridge
from bot.helper.telegram_helper.message_utils import _telegram_length
from bot.core.tg_client import TgClient

# bot.modules registers handlers on import, so it needs a client.
_before, TgClient.bot = TgClient.bot, TgClient.bot or MagicMock()
from bot.modules import filetolink  # noqa: E402

TgClient.bot = _before

BIN = -1009


def media_message(client, number, chat_id=5, **extra):
    return SimpleNamespace(
        id=number, empty=False, chat=SimpleNamespace(id=chat_id), _client=client,
        document=SimpleNamespace(
            file_name=f"<Show> & E{number:03}.mkv", file_size=1024,
            file_unique_id=f"u{number}",
        ),
        reply_markup=None, edit_reply_markup=AsyncMock(), **extra,
    )


class FakeClient:
    def __init__(self, missing=(), refuse=None):
        self.missing, self.refuse, self.calls = set(missing), refuse, []

    async def get_messages(self, chat_id, ids):
        self.calls.append("get")
        return [
            SimpleNamespace(id=i, empty=True, chat=None) if i in self.missing
            else media_message(self, i, chat_id)
            for i in ids
        ]

    async def forward_messages(self, message_ids, hide_sender_name, **_):
        self.calls.append("forward")
        assert hide_sender_name
        if self.refuse:
            raise self.refuse
        # Telegram silently leaves out message 12.
        return [
            media_message(self, i, BIN) for i in message_ids if i != 12
        ]


@pytest.fixture
def chat(monkeypatch):
    log = []
    replies = {"fail_on": ""}

    async def send(message, text, buttons=None, **_):
        log.append(("send", message, text, buttons))
        if replies["fail_on"] and replies["fail_on"] in text:
            return "flood"
        return SimpleNamespace(id=len(log), text=text)

    async def edit(message, text, buttons=None, **_):
        log.append(("edit", message, text, buttons))

    async def delete(message):
        log.append(("delete", message, "", None))

    saved = []

    async def playlist(name, items, **_):
        saved.append(items)
        return "https://x.example/playlist/p" if len(items) > 1 else None

    async def one_by_one(message):
        return media_message(message._client, message.id, BIN)

    monkeypatch.setattr(filetolink, "send_message", send)
    monkeypatch.setattr(filetolink, "edit_message", edit)
    monkeypatch.setattr(filetolink, "delete_message", delete)
    monkeypatch.setattr(filetolink, "create_filetolink_playlist", playlist)
    single = AsyncMock(side_effect=one_by_one)
    monkeypatch.setattr(filetolink, "copy_to_bin", single)
    monkeypatch.setattr(filetolink, "get_user_mention", lambda user: "Someone")
    monkeypatch.setattr(go_bridge, "publish_go_metadata", AsyncMock())
    monkeypatch.setattr(filetolink.database, "clear_filetolink_link", AsyncMock())
    monkeypatch.setattr(filetolink, "make_route_token", lambda *a: f"tok{a[-1]}")
    monkeypatch.setattr(Config, "effective_bin_channel", lambda: BIN)
    monkeypatch.setattr(Config, "BASE_URL", "https://x.example")
    monkeypatch.setattr(Config, "DISABLE_STREAM", False)
    monkeypatch.setattr(Config, "SHORTEN_ENABLED", False)
    monkeypatch.setattr(Config, "MAX_BATCH_FILES", 50)
    return SimpleNamespace(log=log, saved=saved, single=single, replies=replies)


def command(client, text="/link -i 25"):
    return SimpleNamespace(
        text=text, chat=SimpleNamespace(id=5), from_user=SimpleNamespace(id=7),
        sender_chat=None, reply_to_message=media_message(client, 1),
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("text", ["/link -i 25", "/link 25"])
async def test_batch_is_cheap_ordered_and_ends_with_the_playlist(chat, text):
    client = FakeClient(missing={3})
    message = command(client, text)
    await filetolink.link_command_handler(client, message)

    assert client.calls == ["get", "forward"]
    assert [c.args[0].id for c in chat.single.await_args_list] == [12]
    expected = [f"tok{i}" for i in range(1, 26) if i != 3]
    assert [item["token"] for item in chat.saved[0]] == expected

    to_user = [e for e in chat.log if e[0] == "send" and e[1] is message]
    links = to_user[1:-1]
    assert len(links) == 3
    joined = "".join(entry[2] for entry in links)
    assert [t for t in expected if f"/watch/{t}<" in joined and f"/dl/{t}<" in joined] == expected
    assert "&lt;Show&gt; &amp; E001.mkv" in joined
    assert all(_telegram_length(entry[2]) < 4096 for entry in links)

    assert "BATCH COMPLETED" in to_user[-1][2]
    assert "24 of 25" in to_user[-1][2]
    assert "playlist/p" in str(to_user[-1][3])
    assert chat.log[-1][0] == "delete"
    # One logger reply for the whole batch.
    assert sum("FILETOLINK LOGGER" in entry[2] for entry in chat.log) == 1


@pytest.mark.asyncio
async def test_refused_bulk_copy_falls_back_to_single_copies(chat):
    client = FakeClient(refuse=ValueError("nope"))
    await filetolink.link_command_handler(client, command(client, "/link -i 4"))
    assert chat.single.await_count == 4
    assert len(chat.saved[0]) == 4


@pytest.mark.asyncio
async def test_long_flood_is_reported_not_slept_out(chat):
    client = FakeClient(refuse=FloodWait(4000))
    await filetolink.link_command_handler(client, command(client, "/link -i 4"))
    assert chat.log[-1][0] == "edit"
    assert "LINK GENERATION FAILED" in chat.log[-1][2]
    assert not chat.single.await_count


@pytest.mark.asyncio
async def test_unsent_links_are_reported(chat):
    client = FakeClient()
    chat.replies["fail_on"] = "BATCH FILES 11-20"
    message = command(client)
    await filetolink.link_command_handler(client, message)
    last = [e for e in chat.log if e[0] == "send" and e[1] is message][-1][2]
    assert "Not Sent</b> : <code>10<" in last


@pytest.mark.asyncio
async def test_link_range_skips_messages_of_other_chats(chat, monkeypatch):
    client = FakeClient()
    links = [f"tg://openmessage?user_id=5&message_id={i}" for i in range(1, 5)]

    async def resolve(link, user_id):
        if link == "range":
            return links, "user"
        if link == links[0]:
            raise ValueError("deleted")
        return media_message(client, 2), "user"

    async def mixed(chat_id, ids):
        assert (chat_id, ids) == (5, [3, 4])
        return [media_message(client, 3, 99), media_message(client, 4)]

    monkeypatch.setattr(filetolink, "get_tg_link_message", resolve)
    client.get_messages = mixed
    found, asked = await filetolink._collect_sources(
        client, command(client), {"link": "range"}, 1, 50
    )
    assert ([m.id for m in found], asked) == ([2, 4], 4)
