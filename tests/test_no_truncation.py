"""Long texts reach the chat in full instead of being cut."""

from html import unescape
from re import findall, sub
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from pyrogram.errors import MediaCaptionTooLong, MessageTooLong

from bot.helper.telegram_helper import message_utils as mu


def _plain(text):
    return unescape(sub(r"</?[a-zA-Z][^<>]*>", "", text))


class Chat:
    """Bot double that enforces Telegram's length limits."""

    def __init__(self):
        self.sent, self.deleted = [], []

    def message(self, text="", media=None):
        number = len(self.sent) + 1
        msg = SimpleNamespace(
            id=number, chat=SimpleNamespace(id=7), media=media, text=text
        )

        async def reply(text, **_):
            return await self.send_message(7, text)

        async def edit(text, **_):
            self._check(text, 4096, MessageTooLong)
            msg.text = text
            return msg

        async def edit_media(media, **_):
            self._check(media.caption, 1024, MediaCaptionTooLong)
            msg.text = media.caption
            return msg

        async def reply_document(document, **_):
            sent = self.message(document.read().decode(), "document")
            self.sent.append(sent)
            return sent

        msg.reply, msg.edit, msg.edit_media = reply, edit, edit_media
        msg.reply_document = reply_document
        msg.delete = AsyncMock(side_effect=lambda: self.deleted.append(number))
        return msg

    @staticmethod
    def _check(text, limit, error):
        if len(_plain(text).encode("utf-16-le")) // 2 > limit:
            raise error()

    async def send_message(self, chat_id, text, **_):
        self._check(text, 4096, MessageTooLong)
        self.sent.append(self.message(text))
        return self.sent[-1]

    async def send_photo(self, chat_id, photo, caption, **_):
        self._check(caption, 1024, MediaCaptionTooLong)
        self.sent.append(self.message(caption, "photo"))
        return self.sent[-1]


@pytest.fixture
def chat(monkeypatch):
    chat = Chat()
    monkeypatch.setattr(mu.TgClient, "bot", chat)
    monkeypatch.setattr(mu, "Message", SimpleNamespace)
    monkeypatch.setattr(mu.Config, "IMAGES", ["https://x.example/a.jpg"])
    mu._extra_parts.clear()
    return chat


def _text(lines):
    return "Report\n" + "".join(f"<b>Row {i}</b> : <code>a &amp; 😀 b</code>\n" for i in range(lines))


def test_split_keeps_every_character_and_balances_tags():
    text = "<pre>" + "x&lt;😀\n" * 3000 + "</pre>"
    parts = list(mu.split_html(text, 1024))
    assert "".join(map(_plain, parts)) == _plain(text)
    assert all(p.count("<pre>") == p.count("</pre>") == 1 for p in parts)
    sizes = [mu._telegram_length(p) for p in parts]
    assert sizes[0] <= 1024 and max(sizes) <= 4096


async def test_text_too_long_for_a_caption_is_sent_whole_without_the_picture(chat):
    text = _text(100)
    sent = await mu.send_message(7, text, photo="IMAGES")
    assert len(chat.sent) == 1 and not sent.media
    assert _plain(sent.text) == _plain(text) and "<b>Row 99</b>" in sent.text


async def test_file_list_is_cut_between_cards_and_keeps_its_links(chat):
    text = "<b>FILES LIST</b>\n\n" + "".join(
        f"╭─ <b>FILE {i:02d}</b> : <a href='https://t.me/c/1/{i}'>Episode {i}.mkv</a>\n"
        f"├─ <b>Stream</b> : <a href='https://x.example/w/{i}'>Online</a>\n"
        f"╰─ <b>Download</b> : <a href='https://x.example/d/{i}'>Direct Link</a>\n\n"
        for i in range(1, 121)
    )
    await mu.send_message(7, text, photo="thumbnails/1.jpg")
    assert len(chat.sent) > 1
    assert all(m.text.startswith("╭─") for m in chat.sent[1:])
    assert "".join(m.text for m in chat.sent).count("<a href=") == 360


async def test_poster_keeps_the_picture_and_the_rest_follows(chat):
    text = _text(100)
    sent = await mu.send_message(7, text, photo="https://x.example/poster.jpg")
    assert sent.media == "photo" and len(chat.sent) > 1
    assert "".join(_plain(m.text) for m in chat.sent) == _plain(text)


async def test_long_edit_is_complete_and_leaves_no_stale_parts(chat):
    message = chat.message("old")
    text = _text(500)
    await mu.edit_message(message, text)
    assert _plain(message.text + "".join(m.text for m in chat.sent)) == _plain(text)
    extras = [m.id for m in chat.sent]
    await mu.edit_message(message, "short")
    assert message.text == "short" and chat.deleted == extras


async def test_photo_status_that_outgrows_its_caption_becomes_one_text(chat):
    message = chat.message("old", "photo")
    text = _text(100)
    new = await mu.edit_message(message, text, photo="IMAGES")
    assert _plain(new.text) == _plain(text) and chat.deleted == [message.id]
    again = await mu.edit_message(new, text + "more", photo="IMAGES")
    assert again is new and len(chat.sent) == 1


async def test_huge_text_arrives_as_a_file(chat):
    text = "".join(f"<a href='https://x.example/{i}'>File {i}</a>\n" for i in range(9000))
    await mu.send_message(7, text)
    assert len(chat.sent) == 2
    assert len(findall(r"File \d+ \(https://x\.example/\d+\)", chat.sent[1].text)) == 9000


async def test_long_popup_becomes_a_message(chat):
    query = SimpleNamespace(answer=AsyncMock(), message=chat.message())
    await mu.answer_alert(query, "<e>" * 100)
    assert _plain(chat.sent[0].text) == "<e>" * 100


def test_status_pages_hold_every_task_once():
    from bot.helper.ext_utils.status_utils import _status_pages

    tasks = [
        SimpleNamespace(name=lambda n=n: "n" * n, listener=SimpleNamespace(subname=""))
        for n in (20, 255, 90, 250, 250, 250, 40, 30, 20, 10, 255, 5)
    ]
    pages = _status_pages(tasks, 10)
    assert [task for page in pages for task in page] == tasks
    assert all(sum(450 + len(t.name()) for t in page) <= 3600 for page in pages)
    assert len(_status_pages(tasks[:1] * 25, 5)) == 5 and _status_pages([], 5) == [[]]

LONG = "Some Very Long Anime Series Title Season 2 - S02E09 - The Episode With A Long Name 1080p WEB-DL x265"


@pytest.mark.parametrize(
    ("name", "caption", "expected"),
    [
        (LONG[:60] + ".mkv", LONG + ".mkv", LONG + ".mkv"),
        (LONG[:60] + ".mkv", "File: " + LONG + ".mkv | 500 MB\nMore text", LONG + ".mkv"),
        (LONG[:60] + ".mkv", LONG, LONG + ".mkv"),
        (LONG[:53] + "~1a2b3c.mkv", LONG + ".mkv", LONG + ".mkv"),
        (LONG[:56] + ".mkv.001", LONG + ".mkv.001", LONG + ".mkv.001"),
        # Nothing to recover, or the caption is about something else.
        (LONG[:60] + ".mkv", None, LONG[:60] + ".mkv"),
        (LONG[:60] + ".mkv", "A different caption", LONG[:60] + ".mkv"),
        ("Short.mkv", "Short.mkv is a nice file.mkv", "Short.mkv"),
        (LONG + ".mkv", LONG + ".mkv - join us.mkv", LONG + ".mkv"),
        (LONG[:52] + " 720p.mkv", LONG[:52] + " 1080p.mkv", LONG[:52] + " 720p.mkv"),
    ],
)
def test_long_names_cut_by_telegram_come_back_from_the_caption(name, caption, expected):
    from bot.helper.telegram_helper.tg_utils import full_media_name

    assert full_media_name(name, caption) == expected
