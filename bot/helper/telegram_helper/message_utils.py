from asyncio import Event, Lock, gather, sleep, wait_for
from collections import defaultdict
from html import escape as html_escape
from html import unescape
from io import BytesIO
from itertools import islice
from random import choice
from re import DOTALL, sub
from re import compile as re_compile
from re import match as re_match
from re import search as re_search
from secrets import token_hex
from time import time
from urllib.parse import urlsplit

from pyrogram.enums import ButtonStyle, ChatMemberStatus, ChatType, ParseMode
from pyrogram.errors import (
    ChannelInvalid,
    EntityBoundsInvalid,
    FloodWait,
    MediaCaptionTooLong,
    MediaEmpty,
    MessageEmpty,
    MessageIdInvalid,
    MessageNotModified,
    MessageTooLong,
    PeerIdInvalid,
    PhotoInvalidDimensions,
    ReplyMarkupInvalid,
    WebpageCurlFailed,
    WebpageMediaEmpty,
)
from pyrogram.types import (
    InputMediaAnimation,
    InputMediaDocument,
    InputMediaPhoto,
    Message,
    ReplyParameters,
)

try:
    from pyrogram.errors import FloodPremiumWait
except ImportError:
    FloodPremiumWait = FloodWait

from ... import (
    LOGGER,
    bot_cache,
    categories_dict,
    intervals,
    status_dict,
    task_dict,
    task_dict_lock,
    user_data,
)
from ...core.config_manager import Config
from ...core.tg_client import TgClient
from ..ext_utils.bot_utils import SetInterval, download_image_url, fetch_drive_cat
from ..ext_utils.exceptions import TgLinkException
from ..ext_utils.status_utils import get_idle_status_message, get_readable_message
from ..ext_utils.task_guard import is_sudo_user
from .button_build import ButtonMaker
from .inline_ui import style_inline_text

GALLERY_ANIMATION_PREFIX = "animation:"
GALLERY_DOCUMENT_PREFIX = "document:"
_MAX_TELEGRAM_ATTEMPTS = 3
_CAPTION_LIMIT = 1024
_TEXT_LIMIT = 4096
# Longer than this many messages: the first one, then everything as a file.
_MAX_TEXT_PARTS = 5
_HTML_TAG = re_compile(r"</?[a-zA-Z][^<>]*>")
_HTML_TOKEN = re_compile(r"</?[a-zA-Z][^<>]*>|&#?\w+;|.", DOTALL)
# (chat id, message id) -> messages holding the rest of its text.
_extra_parts = {}


def gallery_animation(media):
    """Mark a Telegram file ID or URL as an animated gallery item."""
    return f"{GALLERY_ANIMATION_PREFIX}{media}"


def gallery_document(media):
    """Mark a Telegram file ID as a document-backed gallery item."""
    return f"{GALLERY_DOCUMENT_PREFIX}{media}"


def _resolve_gallery_media(media):
    if media == "IMAGES":
        if Config.IMAGES:
            Config.USE_IMAGES = True
            media = choice(Config.IMAGES)  # noqa: S311 - display image selection
        else:
            return None, "photo"
    if not media:
        return None, "photo"

    media = str(media)
    if media.startswith(GALLERY_ANIMATION_PREFIX):
        return media[len(GALLERY_ANIMATION_PREFIX) :], "animation"
    if media.startswith(GALLERY_DOCUMENT_PREFIX):
        return media[len(GALLERY_DOCUMENT_PREFIX) :], "document"

    # Backward-compatible support for GIF URLs/local paths already present
    # in IMAGES before typed animation entries were introduced.
    try:
        path = urlsplit(media).path
    except ValueError:
        path = media
    media_type = "animation" if path.lower().endswith(".gif") else "photo"
    return media, media_type


def _gallery_input_media(media, caption, media_type, **kwargs):
    media_class = {
        "animation": InputMediaAnimation,
        "document": InputMediaDocument,
        "photo": InputMediaPhoto,
    }[media_type]
    return media_class(media=media, caption=caption, **kwargs)


def _animation_file_id_is_document(error):
    return (
        isinstance(error, ValueError)
        and "Expected ANIMATION, got DOCUMENT file id instead" in str(error)
    )


def _telegram_length(text):
    """Telegram counts UTF-16 units, without the HTML markup."""
    return len(unescape(_HTML_TAG.sub("", text)).encode("utf-16-le")) // 2


def split_html(text, first_limit=_TEXT_LIMIT):
    """Yield all of ``text`` in parts Telegram accepts, each with balanced tags."""
    limit, size = first_limit, 0
    part, open_tags = [], []
    # Where to cut, as (tokens before it, open tags): blank line, else newline.
    card_end = line_end = None
    for token in _HTML_TOKEN.findall(text):
        if len(token) > 1 and token[0] == "<":
            part.append(token)
            if token[1] != "/":
                open_tags.append(token)
            elif open_tags:
                open_tags.pop()
            continue
        width = _telegram_length(token)
        if size + width > limit:
            cut, tags = card_end or line_end or (len(part), list(open_tags))
            closing = "".join(
                f"</{re_match(r'<([a-zA-Z0-9-]+)', tag)[1]}>" for tag in reversed(tags)
            )
            yield "".join(part[:cut]) + closing
            part = tags + part[cut:]
            size = _telegram_length("".join(part))
            limit, card_end, line_end = _TEXT_LIMIT, None, None
        part.append(token)
        size += width
        if token == "\n" and size > limit // 2:  # noqa: S105
            line_end = (len(part), list(open_tags))
            if part[-2:] == ["\n", "\n"]:
                card_end = line_end
    if _HTML_TAG.sub("", "".join(part)).strip():
        yield "".join(part)


def _message_key(message):
    return getattr(getattr(message, "chat", None), "id", None), getattr(
        message, "id", None
    )


async def _send_rest(first, parts, text, block):
    """Reply to ``first`` with the parts it could not hold."""
    if not getattr(first, "id", None):
        return
    if len(parts) > _MAX_TEXT_PARTS:
        links = sub(r"""<a href=["']([^"']+)["']>(.*?)</a>""", r"\2 (\1)", text)
        with BytesIO(unescape(_HTML_TAG.sub("", links)).encode()) as out_file:
            out_file.name = "full_text.txt"
            extras = [await send_file(first, out_file, "Full text")]
    else:
        extras = [
            await send_message(first, part, block=block, _attempt=2)
            for part in parts[1:]
        ]
    # shortcut: kept in memory, so parts sent before a restart stay in the chat.
    _extra_parts[_message_key(first)] = extras
    if len(_extra_parts) > 1000:
        del _extra_parts[next(iter(_extra_parts))]


async def _replace_message(message, text, buttons, block, photo=None):
    """Swap a message for a new one: Telegram cannot turn a photo into text."""
    thread_id = getattr(message, "message_thread_id", None)
    topic = {"message_thread_id": thread_id} if thread_id else {}
    new_message = await send_message(
        message.chat.id, text, buttons, block, photo, _attempt=2, **topic
    )
    if getattr(new_message, "id", None):
        await delete_message(message)
    return new_message


async def answer_alert(query, text):
    """Popup when it fits Telegram's 200 characters, otherwise a message."""
    if len(text) <= 200:
        return await query.answer(text, show_alert=True)
    await query.answer()
    return await send_message(query.message, html_escape(text))


async def _send_text(message, text, buttons=None, **kwargs):
    send_options = {
        "disable_web_page_preview": True,
        "disable_notification": True,
        "reply_markup": buttons,
        **kwargs,
    }
    if isinstance(message, (int, str)):
        try:
            chat_id = int(message)
        except ValueError:
            chat_id = message
        return await TgClient.bot.send_message(
            chat_id=chat_id,
            text=text,
            **send_options,
        )
    send_options.setdefault(
        "reply_parameters",
        ReplyParameters(message_id=message.id),
    )
    return await message.reply(
        text=text,
        **send_options,
    )


async def send_message(
    message,
    text,
    buttons=None,
    block=True,
    photo=None,
    _attempt=1,
    **kwargs,
):
    if _attempt == 1:  # retries and continuation parts are already styled
        text = style_inline_text(text, has_buttons=buttons is not None)
    original_media = photo
    try:
        if photo:
            try:
                photo, media_type = _resolve_gallery_media(photo)
                if photo is None:
                    return await _send_text(message, text, buttons, **kwargs)
                if isinstance(message, Message):
                    send_target = message
                    send_kwargs = {
                        "reply_parameters": ReplyParameters(message_id=message.id)
                    }
                    method_prefix = "reply"
                else:
                    send_target = TgClient.bot
                    send_kwargs = {"chat_id": message}
                    method_prefix = "send"

                async def send_gallery_item(item_type):
                    send_media = getattr(
                        send_target, f"{method_prefix}_{item_type}"
                    )
                    return await send_media(
                        **send_kwargs,
                        **{item_type: photo},
                        caption=text,
                        reply_markup=buttons,
                        disable_notification=True,
                        **kwargs,
                    )

                try:
                    return await send_gallery_item(media_type)
                except ValueError as e:
                    if (
                        media_type == "animation"
                        and _animation_file_id_is_document(e)
                    ):
                        return await send_gallery_item("document")
                    raise
            except FloodWait as f:
                LOGGER.warning(str(f))
                if not block or _attempt >= _MAX_TELEGRAM_ATTEMPTS:
                    return str(f)
                await sleep(f.value * 1.2)
                return await send_message(
                    message,
                    text,
                    buttons,
                    block,
                    original_media,
                    _attempt=_attempt + 1,
                    **kwargs,
                )
            except MediaCaptionTooLong as error:
                if _attempt >= _MAX_TELEGRAM_ATTEMPTS:
                    return str(error)
                # Bot images and thumbnails (not poster URLs) are decoration:
                # the text in one piece is worth more.
                if not str(original_media).startswith(("http://", "https://")):
                    return await send_message(
                        message, text, buttons, block, _attempt=_attempt + 1, **kwargs
                    )
                parts = list(
                    islice(split_html(text, _CAPTION_LIMIT), _MAX_TEXT_PARTS + 1)
                )
                if len(parts) < 2:
                    return str(error)
                first = await send_message(
                    message,
                    parts[0],
                    buttons,
                    block,
                    original_media,
                    _attempt=_attempt + 1,
                    **kwargs,
                )
                await _send_rest(first, parts, text, block)
                return first
            except (
                PhotoInvalidDimensions,
                WebpageCurlFailed,
                WebpageMediaEmpty,
                MediaEmpty,
            ):
                try:
                    des_dir = (
                        await download_image_url(photo)
                        if str(photo).startswith(("http://", "https://"))
                        else None
                    )
                    if des_dir:
                        fallback_media = (
                            gallery_animation(des_dir)
                            if media_type == "animation"
                            else (
                                gallery_document(des_dir)
                                if media_type == "document"
                                else des_dir
                            )
                        )
                        msg = await send_message(
                            message,
                            text,
                            buttons,
                            block,
                            fallback_media,
                            _attempt=_attempt + 1,
                            **kwargs,
                        )
                        from aiofiles.os import remove as aioremove

                        await aioremove(des_dir)
                        return msg
                except Exception:
                    LOGGER.error("Failed to send fallback photo", exc_info=True)
                return await _send_text(message, text, buttons, **kwargs)
            except Exception:
                LOGGER.error("Error while sending photo", exc_info=True)
                return await _send_text(message, text, buttons, **kwargs)

        return await _send_text(message, text, buttons, **kwargs)
    except FloodWait as f:
        LOGGER.warning(str(f))
        if not block or _attempt >= _MAX_TELEGRAM_ATTEMPTS:
            return str(f)
        await sleep(f.value * 1.2)
        return await send_message(
            message,
            text,
            buttons,
            block,
            original_media,
            _attempt=_attempt + 1,
            **kwargs,
        )
    except ReplyMarkupInvalid as rmi:
        LOGGER.warning(str(rmi))
        if _attempt >= _MAX_TELEGRAM_ATTEMPTS:
            return str(rmi)
        return await send_message(
            message,
            text,
            None,
            block,
            original_media,
            _attempt=_attempt + 1,
            **kwargs,
        )
    except MessageTooLong as error:
        if _attempt >= _MAX_TELEGRAM_ATTEMPTS:
            return str(error)
        parts = list(islice(split_html(text), _MAX_TEXT_PARTS + 1))
        if len(parts) < 2:
            return str(error)
        first = await send_message(
            message, parts[0], buttons, block, _attempt=_attempt + 1, **kwargs
        )
        await _send_rest(first, parts, text, block)
        return first
    except MessageEmpty as error:
        LOGGER.warning("Telegram rejected an empty message for %r", message)
        return str(error)
    except EntityBoundsInvalid as error:
        if _attempt >= _MAX_TELEGRAM_ATTEMPTS:
            return str(error)
        retry_kwargs = {**kwargs, "parse_mode": ParseMode.DISABLED}
        return await send_message(
            message,
            text,
            buttons,
            block,
            original_media,
            _attempt=_attempt + 1,
            **retry_kwargs,
        )
    except PeerIdInvalid as error:
        LOGGER.warning("Telegram peer is unknown or invalid: %r", message)
        return str(error)
    except ConnectionError:
        return
    except Exception as e:
        if type(e).__name__ == "PeerIdInvalid":
            LOGGER.warning("Telegram peer is unknown or invalid: %r", message)
            return str(e)
        LOGGER.error(str(e), exc_info=True)
        return str(e)



async def edit_message(
    message,
    text,
    buttons=None,
    block=True,
    photo=None,
    _attempt=1,
):
    if _attempt == 1:
        text = style_inline_text(text, has_buttons=buttons is not None)
    if extras := _extra_parts.pop(_message_key(message), None):
        await delete_message(*extras)
    if photo and not message.media and _telegram_length(text) > _CAPTION_LIMIT:
        photo = None
    original_media = photo
    try:
        photo, media_type = _resolve_gallery_media(photo)
        if message.media:
            if photo:
                input_media = _gallery_input_media(photo, text, media_type)
                try:
                    return await message.edit_media(
                        input_media, reply_markup=buttons
                    )
                except ValueError as e:
                    if (
                        media_type == "animation"
                        and _animation_file_id_is_document(e)
                    ):
                        media_type = "document"
                        return await message.edit_media(
                            _gallery_input_media(photo, text, media_type),
                            reply_markup=buttons,
                        )
                    raise
                except (
                    PhotoInvalidDimensions,
                    WebpageCurlFailed,
                    WebpageMediaEmpty,
                    MediaEmpty,
                ):
                    des_dir = (
                        await download_image_url(photo)
                        if str(photo).startswith(("http://", "https://"))
                        else None
                    )
                    if des_dir:
                        fallback_media = _gallery_input_media(
                            des_dir,
                            text,
                            media_type,
                        )
                        msg = await message.edit_media(
                            fallback_media, reply_markup=buttons
                        )
                        from aiofiles.os import remove as aioremove

                        await aioremove(des_dir)
                        return msg
                    return await message.edit_caption(
                        caption=text, reply_markup=buttons
                    )
            return await message.edit_caption(caption=text, reply_markup=buttons)
        if photo:
            try:
                return await _replace_message(
                    message, text, buttons, block, original_media
                )
            except Exception:
                LOGGER.error("Failed to replace text message with photo", exc_info=True)
        return await message.edit(
            text=text,
            disable_web_page_preview=True,
            reply_markup=buttons,
        )
    except (MessageNotModified, MessageEmpty, MessageIdInvalid):
        pass
    except EntityBoundsInvalid:
        if message.media:
            return await message.edit_caption(
                caption=text,
                reply_markup=buttons,
                parse_mode=ParseMode.DISABLED,
            )
        return await message.edit(
            text=text,
            disable_web_page_preview=True,
            reply_markup=buttons,
            parse_mode=ParseMode.DISABLED,
        )
    except MediaCaptionTooLong:
        return await _replace_message(message, text, buttons, block)
    except MessageTooLong as error:
        parts = list(islice(split_html(text), _MAX_TEXT_PARTS + 1))
        if len(parts) < 2:
            return str(error)
        edited = await edit_message(
            message, parts[0], buttons, block, _attempt=_attempt + 1
        )
        if not isinstance(edited, str):
            await _send_rest(message, parts, text, block)
        return edited
    except ReplyMarkupInvalid as rmi:
        LOGGER.warning(str(rmi))
        if _attempt >= _MAX_TELEGRAM_ATTEMPTS:
            return str(rmi)
        return await edit_message(
            message,
            text,
            None,
            block,
            original_media,
            _attempt=_attempt + 1,
        )
    except FloodWait as f:
        LOGGER.warning(str(f))
        if not block or _attempt >= _MAX_TELEGRAM_ATTEMPTS:
            return str(f)
        await sleep(f.value * 1.2)
        return await edit_message(
            message,
            text,
            buttons,
            block,
            original_media,
            _attempt=_attempt + 1,
        )
    except OSError:
        return
    except Exception as e:
        LOGGER.error(str(e), exc_info=True)
        return str(e)


async def edit_reply_markup(message, buttons, _attempt=1):
    try:
        return await message.edit_reply_markup(reply_markup=buttons)
    except (MessageNotModified, MessageIdInvalid):
        pass
    except FloodWait as f:
        LOGGER.warning(str(f))
        if _attempt >= _MAX_TELEGRAM_ATTEMPTS:
            return str(f)
        await sleep(f.value * 1.2)
        return await edit_reply_markup(
            message,
            buttons,
            _attempt=_attempt + 1,
        )
    except OSError:
        return
    except Exception as e:
        LOGGER.error(str(e), exc_info=True)
        return str(e)


async def send_file(message, file, caption="", buttons=None, _attempt=1):
    caption = style_inline_text(caption, has_buttons=buttons is not None)
    try:
        return await message.reply_document(
            document=file,
            reply_parameters=ReplyParameters(message_id=message.id),
            caption=caption,
            disable_notification=True,
            reply_markup=buttons,
        )
    except FloodWait as f:
        LOGGER.warning(str(f))
        if _attempt >= _MAX_TELEGRAM_ATTEMPTS:
            return str(f)
        await sleep(f.value * 1.2)
        return await send_file(
            message,
            file,
            caption,
            buttons,
            _attempt=_attempt + 1,
        )
    except ConnectionError:
        return
    except Exception as e:
        LOGGER.error(str(e), exc_info=True)
        return str(e)


async def send_rss(text, chat_id, thread_id, _attempt=1):
    try:
        app = TgClient.user or TgClient.bot
        return await app.send_message(
            chat_id=chat_id,
            text=text,
            disable_web_page_preview=True,
            message_thread_id=thread_id,
            disable_notification=True,
        )
    except (FloodWait, FloodPremiumWait) as f:
        LOGGER.warning(str(f))
        if _attempt >= _MAX_TELEGRAM_ATTEMPTS:
            return str(f)
        await sleep(f.value * 1.2)
        return await send_rss(
            text,
            chat_id,
            thread_id,
            _attempt=_attempt + 1,
        )
    except MessageTooLong as error:
        if _attempt >= _MAX_TELEGRAM_ATTEMPTS:
            return str(error)
        sent = None
        for part in split_html(text):
            sent = await send_rss(part, chat_id, thread_id, _attempt=_attempt + 1)
        return sent
    except ConnectionError:
        return
    except Exception as e:
        LOGGER.error(str(e), exc_info=True)
        return str(e)


async def delete_message(*args):
    extras = [
        extra for msg in args for extra in _extra_parts.pop(_message_key(msg), ())
    ]
    tasks = [msg.delete() for msg in (*args, *extras) if isinstance(msg, Message)]
    if not tasks:
        return
    results = await gather(*tasks, return_exceptions=True)
    for result in results:
        if isinstance(result, Exception):
            err_msg = str(result)
            if "MESSAGE_DELETE_FORBIDDEN" in err_msg:
                LOGGER.debug("Could not delete message (likely a service message or no permissions).")
            else:
                LOGGER.error(err_msg)


async def delete_links(message, preserve_reply=False):
    if Config.DELETE_LINKS:
        if preserve_reply:
            await delete_message(message)
        else:
            await delete_message(message, message.reply_to_message)


async def auto_delete_message(*args, stime=90):
    await sleep(stime)
    await delete_message(*args)


async def delete_status():
    async with task_dict_lock:
        for key, data in list(status_dict.items()):
            try:
                await delete_message(data["message"])
                del status_dict[key]
            except Exception as e:
                LOGGER.error(str(e))


async def _may_read_owner_chat(user_id, chat):
    """Whether this user may get messages that only the owner's account can see."""
    if is_sudo_user(user_id):
        return True
    if chat.type in (ChatType.PRIVATE, ChatType.BOT):
        return False
    # Channels publish content, and Telegram hides their members from non-admins.
    if chat.type == ChatType.CHANNEL or getattr(chat, "username", None):
        return True
    try:
        member = await TgClient.user.get_chat_member(chat.id, user_id)
    except Exception:
        return False
    if member.status == ChatMemberStatus.RESTRICTED:
        return bool(member.is_member)
    return member.status not in (ChatMemberStatus.LEFT, ChatMemberStatus.BANNED)


_NOT_YOUR_CHAT = (
    "This is a private chat of the bot owner's account. "
    "Only sudo users or members of that group can use it."
)


async def get_tg_link_message(link, user_id=0):
    """Fetch a linked message for ``user_id``, who is unprivileged by default."""
    message = None
    links = []
    if link.startswith(
        (
            "https://t.me/",
            "https://telegram.me/",
            "https://telegram.dog/",
            "https://telegram.space/",
        )
    ):
        private = False
        msg = re_match(
            r"https:\/\/(t\.me|telegram\.me|telegram\.dog|telegram\.space)\/(?:c\/)?([^\/]+)(?:\/[^\/]+)?\/([0-9-]+)",
            link,
        )
    else:
        private = True
        msg = re_match(
            r"tg:\/\/(openmessage)\?user_id=([0-9]+)&message_id=([0-9-]+)", link
        )
        if not TgClient.user:
            raise TgLinkException("USER_SESSION_STRING required for this private link!")

    if msg is None:
        raise TgLinkException("That is not a telegram message link!")
    chat = msg[2]
    msg_id = msg[3]
    if "-" in msg_id:
        start_id, end_id = msg_id.split("-")
        msg_id = start_id = int(start_id)
        end_id = int(end_id)
        btw = end_id - start_id
        if private:
            link = link.split("&message_id=")[0]
            links.append(f"{link}&message_id={start_id}")
            for _ in range(btw):
                start_id += 1
                links.append(f"{link}&message_id={start_id}")
        else:
            link = link.rsplit("/", 1)[0]
            links.append(f"{link}/{start_id}")
            for _ in range(btw):
                start_id += 1
                links.append(f"{link}/{start_id}")
    else:
        msg_id = int(msg_id)

    if chat.isdigit():
        chat = int(chat) if private else int(f"-100{chat}")

    if not private:
        try:
            message = await TgClient.bot.get_messages(chat_id=chat, message_ids=msg_id)
            # Username links to a person resolve to the bot's own PMs, which hold
            # other users' files.
            if message.empty or message.chat.type in (ChatType.PRIVATE, ChatType.BOT):
                private = True
        except Exception as e:
            private = True
            if not TgClient.user:
                raise e

    if not private:
        return (links, "bot") if links else (message, "bot")
    elif TgClient.user:
        try:
            user_message = await TgClient.user.get_messages(
                chat_id=chat, message_ids=msg_id
            )
        except Exception as e:
            raise TgLinkException(
                f"You don't have access to this chat!. ERROR: {e}"
            ) from e
        # Same trap for the owner's account: only the dialog named in the link.
        if user_message.empty or (
            user_message.chat.type in (ChatType.PRIVATE, ChatType.BOT)
            and user_message.chat.id != chat
        ):
            raise TgLinkException("You don't have access to this chat!")
        if not await _may_read_owner_chat(user_id, user_message.chat):
            raise TgLinkException(_NOT_YOUR_CHAT)
        return (links, "user") if links else (user_message, "user")
    else:
        raise TgLinkException("Private: Please report!")


_TG_HOSTS = r"t\.me|telegram\.me|telegram\.dog|telegram\.space"
_TG_PUBLIC = re_compile(
    rf"^https://(?:{_TG_HOSTS})/(?:c/(\d+)|(?!c/)([^/?#]+))"
    r"(?:/(\d+))?/(\d+)(?:-(\d+))?/?(?:\?(?!(?:\S*&)?comment=)\S*)?$"
)
_TG_PRIVATE = re_compile(
    r"^tg://openmessage\?user_id=(\d+)&message_id=(\d+)(?:-(\d+))?$"
)


class TgLink:
    __slots__ = ("chat", "thread_id", "start_id", "end_id", "private")

    def __init__(self, chat, thread_id, start_id, end_id, private):
        self.chat = chat
        self.thread_id = thread_id
        self.start_id = start_id
        self.end_id = end_id
        self.private = private

    @classmethod
    def parse(cls, link):
        link = (link or "").strip()
        found = _TG_PRIVATE.match(link)
        if found:
            start = int(found[2])
            end = int(found[3]) if found[3] else start
            return cls(int(found[1]), None, *sorted((start, end)), True)
        found = _TG_PUBLIC.match(link)
        if not found:
            return None
        if found[1]:
            chat = int(f"-100{found[1]}")
        else:
            chat = found[2]
            if chat.isdigit():
                chat = int(chat)
        thread_id = int(found[3]) if found[3] else None
        start = int(found[4])
        end = int(found[5]) if found[5] else start
        return cls(chat, thread_id, *sorted((start, end)), False)

    @property
    def count(self):
        return self.end_id - self.start_id + 1

    def ids(self, cap=0):
        end = self.end_id
        if cap and self.count > cap:
            end = self.start_id + cap - 1
        return range(self.start_id, end + 1)


class TgSource:
    CHUNK = 200

    @staticmethod
    def parse(link, limit=0):
        parsed = TgLink.parse(link)
        if parsed is None:
            raise TgLinkException("That is not a telegram message link!")
        if limit and parsed.count > limit:
            raise TgLinkException(
                f"That range is {parsed.count} messages, the limit is {limit}."
            )
        return parsed

    @classmethod
    async def _can_read(cls, client, source, user_id=0):
        # Any message of the range proves access; the first may be deleted.
        ids = source.ids()
        half = cls.CHUNK // 2
        ids = sorted({*ids[:half], *ids[-half:]})
        async for batch in cls.stream(client, source.chat, ids):
            # In a one-to-one chat Telegram looks ids up in the whole account
            # and ignores the peer, so a username link must be a real chat.
            for m in batch:
                if source.private or m.chat.type not in (
                    ChatType.PRIVATE,
                    ChatType.BOT,
                ):
                    if client is TgClient.user and not await _may_read_owner_chat(
                        user_id, m.chat
                    ):
                        raise TgLinkException(_NOT_YOUR_CHAT)
                    return True
        return False

    @classmethod
    async def open(cls, source, *clients, user_id=0):
        """Return the first client that can read the range for ``user_id``."""
        reason = ""
        for client in clients:
            # tg://openmessage points into a user account's own dialogs. The
            # bot's dialogs hold other users' files and are never a source.
            if client is None or source.private and client is TgClient.bot:
                continue
            try:
                try:
                    found = await cls._can_read(client, source, user_id)
                except (PeerIdInvalid, ChannelInvalid):
                    if client is TgClient.bot or not isinstance(source.chat, int):
                        raise
                    # A string session starts without any cached private chats.
                    await TgClient.get_user_chat(source.chat, client)
                    found = await cls._can_read(client, source, user_id)
            except Exception as err:
                reason = f" ERROR: {err}"
                continue
            if found:
                return client
        raise TgLinkException(f"You don't have access to this chat!{reason}")

    @classmethod
    async def stream(cls, client, chat, ids, chunk=0):
        step = chunk or cls.CHUNK
        total = len(ids)
        for at in range(0, total, step):
            found = await client.get_messages(
                chat_id=chat, message_ids=list(ids[at : at + step])
            )
            if not isinstance(found, list):
                found = [found]
            alive = [
                m
                for m in found
                if m is not None
                and not m.empty
                # Positive ids are one-to-one chats, see _can_read.
                and (not isinstance(chat, int) or chat < 0 or m.chat.id == chat)
            ]
            alive.sort(key=lambda m: m.id)
            yield alive


# Per-chat order for status messages, so Telegram calls run outside task_dict_lock.
_status_locks = defaultdict(Lock)


async def update_status_message(sid, force=False):
    if intervals["stopAll"]:
        return
    async with _status_locks[sid]:
        async with task_dict_lock:
            entry = status_dict.get(sid)
            if not entry:
                if obj := intervals["status"].get(sid):
                    obj.cancel()
                    del intervals["status"][sid]
                return
            if time() < entry.get("flood_until", 0):
                return
            # Keep a small per-message guard for Telegram, but do not silently
            # override a configured interval below three seconds.
            min_interval = max(1, min(int(Config.STATUS_UPDATE_INTERVAL), 3))
            if not force and time() - entry["time"] < min_interval:
                return
            entry["time"] = time()
            is_user = entry["is_user"]
            if entry.get("view", "tasks") == "filetolink":
                from bot.modules.filetolink import build_filetolink_status

                text, buttons = build_filetolink_status(
                    sid,
                    page_no=entry.get("filetolink_page", 1),
                )
            elif not is_user and not task_dict:
                text, buttons = get_idle_status_message(sid)
            else:
                text, buttons = await get_readable_message(
                    sid,
                    is_user,
                    entry["page_no"],
                    entry["status"],
                    entry["page_step"],
                )
            if text is None:
                if is_user:
                    del status_dict[sid]
                    if obj := intervals["status"].get(sid):
                        obj.cancel()
                        del intervals["status"][sid]
                    return
                text, buttons = get_idle_status_message(sid)
            if text == entry["message"].text:
                return
        message = await edit_message(
            entry["message"], text, buttons, block=False, photo="IMAGES"
        )
        async with task_dict_lock:
            if status_dict.get(sid) is not entry:
                return
            if isinstance(message, str):
                if "FLOOD_WAIT" in message:
                    wait_match = re_search(r"wait (\d+) seconds", message)
                    wait_seconds = (
                        int(wait_match.group(1))
                        if wait_match
                        else Config.STATUS_UPDATE_INTERVAL
                    )
                    entry["flood_until"] = time() + wait_seconds
                    LOGGER.warning(
                        "Status updates for %s paused for %ss due to Telegram FloodWait.",
                        sid,
                        wait_seconds,
                    )
                    return
                if message.startswith("Telegram says: [40"):
                    del status_dict[sid]
                    if obj := intervals["status"].get(sid):
                        obj.cancel()
                        del intervals["status"][sid]
                else:
                    LOGGER.error(
                        f"Status with id: {sid} haven't been updated. Error: {message}"
                    )
                return
            # edit_message may replace a text status with a new photo message
            # (and delete the old one). Track the replacement; otherwise every
            # tick would edit the deleted message and post yet another photo.
            if (
                message is not None
                and getattr(message, "id", None) is not None
                and message.id != entry["message"].id
            ):
                entry["message"] = message
            entry["message"].text = text
            entry["time"] = time()


async def send_status_message(msg, user_id=0):
    if intervals["stopAll"]:
        return
    sid = user_id or msg.chat.id
    is_user = bool(user_id)
    async with _status_locks[sid]:
        async with task_dict_lock:
            entry = status_dict.get(sid)
            if not is_user and not task_dict:
                text, buttons = get_idle_status_message(sid)
            elif entry:
                text, buttons = await get_readable_message(
                    sid,
                    is_user,
                    entry["page_no"],
                    entry["status"],
                    entry["page_step"],
                )
            else:
                text, buttons = await get_readable_message(sid, is_user)
            if text is None:
                if is_user:
                    if entry:
                        del status_dict[sid]
                        if obj := intervals["status"].get(sid):
                            obj.cancel()
                            del intervals["status"][sid]
                    return
                text, buttons = get_idle_status_message(sid)
        message = await send_message(msg, text, buttons, block=False, photo="IMAGES")
        if isinstance(message, str):
            LOGGER.error(f"Status with id: {sid} haven't been sent. Error: {message}")
            return
        if entry:
            await delete_message(entry["message"])
        message.text = text
        async with task_dict_lock:
            if entry and status_dict.get(sid) is entry:
                entry.update({"message": message, "time": time(), "view": "tasks"})
            else:
                status_dict[sid] = {
                    "message": message,
                    "time": time(),
                    "page_no": 1,
                    "page_step": 1,
                    "status": "All",
                    "is_user": is_user,
                }
            if not intervals["status"].get(sid) and not is_user:
                intervals["status"][sid] = SetInterval(
                    max(1, int(Config.STATUS_UPDATE_INTERVAL)),
                    update_status_message,
                    sid,
                )


def get_drive_categories(user_id):
    user_settings = user_data.get(user_id, {})
    default_id = user_settings.get("GDRIVE_ID") or Config.GDRIVE_ID
    categories = fetch_drive_cat(user_id).copy()
    for name, category in categories_dict.items():
        categories.setdefault(name, category)
    if default_id:
        categories.pop("Default", None)
        categories = {
            "Default": {
                "drive_id": default_id,
                "index_link": user_settings.get("INDEX_URL") or Config.INDEX_URL,
            },
            **categories,
        }
    return categories


def drive_category_prompt(picker_id, state):
    buttons = ButtonMaker()
    selected = state["selected"] or 0
    categories = state["categories"]
    for index, (name, _) in enumerate(categories):
        buttons.data_button(
            f'{"✓️" if index == selected else ""} {name}',
            f"scat {picker_id} {index}",
        )
    buttons.data_button(
        "Cancel", f"scat {picker_id} cancel", "footer", style=ButtonStyle.DANGER
    )
    buttons.data_button(
        "Done", f"scat {picker_id} done", "footer", style=ButtonStyle.SUCCESS
    )
    return (
        f"<b>Select the category where you want to upload</b>\n\n"
        f"<i><b>Upload Category:</b></i> <code>{html_escape(categories[selected][0])}</code>\n\n"
        f"<b>Timeout:</b> 60 sec",
        buttons.build_menu(3),
    )


async def open_category_btns(message, *, use_default_on_timeout=False):
    sender = message.from_user or message.sender_chat
    categories = tuple(
        (name, category)
        for name, category in get_drive_categories(sender.id).items()
        if category.get("drive_id")
    )
    if not categories:
        return None, None, False

    picker_id = token_hex(8)
    key = ("drive_category", picker_id)
    state = {
        "user_id": sender.id,
        "chat_id": message.chat.id,
        "categories": categories,
        "selected": None,
        "finished": Event(),
        "cancelled": False,
    }
    bot_cache[key] = state
    try:
        prompt = await send_message(message, *drive_category_prompt(picker_id, state))
        if not isinstance(prompt, Message):
            raise ValueError("Could not send the Drive Category picker. Try again.")

        try:
            await wait_for(state["finished"].wait(), timeout=60)
        except TimeoutError:
            state["finished"].set()
            if use_default_on_timeout and state["selected"] is None:
                state["selected"] = 0

        if state["cancelled"]:
            await edit_message(prompt, "<b>Task Cancelled</b>")
            return None, None, True
        await delete_message(prompt)
        if state["selected"] is None:
            return None, None, False
        category = categories[state["selected"]][1]
        return category["drive_id"], category.get("index_link"), False
    finally:
        bot_cache.pop(key, None)


def build_leech_dump_selection_buttons(user_id, msg_id, dumps, selected):
    buttons = ButtonMaker()
    for index, (name, _chat_id, _topic_id) in enumerate(dumps):
        mark = "☑" if index in selected else "☐"
        buttons.data_button(
            f"{mark} {name}",
            f"dsel {user_id} {msg_id} {index}",
        )
    buttons.data_button(
        "Select All", f"dsel {user_id} {msg_id} all", "header"
    )
    buttons.data_button(
        "Cancel", f"dsel {user_id} {msg_id} cancel", "footer",
        style=ButtonStyle.DANGER,
    )
    buttons.data_button(
        "Done", f"dsel {user_id} {msg_id} done", "footer",
        style=ButtonStyle.SUCCESS,
    )
    return buttons.build_menu(2)


def leech_dump_selection_text(dumps, selected):
    selected_names = [dumps[index][0] for index in sorted(selected)]
    selection = (
        "\n".join(f"☑ {html_escape(name)}" for name in selected_names)
        if selected_names
        else "None"
    )
    return (
        "<b>Select up to 3 Leech Dumps</b>\n\n"
        "Tap individual dumps, or use <b>Select All</b> to send every file "
        "to every saved destination.\n\n"
        f"<b>Selected ({len(selected)}/3):</b>\n{selection}\n\n"
        "<i>If time expires, the current selection is used; when nothing is "
        "selected, all dumps are used.</i>"
    )


async def open_leech_dump_btns(message, dumps):
    """Open the per-task named dump picker and return canonical selections."""
    sender = message.from_user or message.sender_chat
    user_id = sender.id
    msg_id = message.id
    cache_key = ("leech_dump", user_id, message.chat.id, msg_id)
    state = {
        "dumps": list(dumps),
        "selected": set(),
        "done": False,
        "cancelled": False,
    }
    bot_cache[cache_key] = state
    prompt = await send_message(
        message,
        leech_dump_selection_text(state["dumps"], state["selected"]),
        build_leech_dump_selection_buttons(
            user_id, msg_id, state["dumps"], state["selected"]
        ),
    )
    try:
        started = time()
        while time() - started <= 60:
            await sleep(0.5)
            if state["done"] or state["cancelled"]:
                break

        if state["cancelled"]:
            await edit_message(prompt, "<b>Task cancelled.</b>")
            return [], True

        selected = state["selected"] or set(range(len(state["dumps"])))
        await delete_message(prompt)
        return [state["dumps"][index] for index in sorted(selected)], False
    finally:
        bot_cache.pop(cache_key, None)


async def open_drive_clean(message):
    user_id = message.from_user.id
    msg_id = message.id
    buttons = ButtonMaker()
    dcats = fetch_drive_cat(user_id)
    default_id = user_data.get(user_id, {}).get("GDRIVE_ID") or Config.GDRIVE_ID
    default_index = user_data.get(user_id, {}).get("INDEX_URL") or Config.INDEX_URL
    merged = {
        "Default": {"drive_id": default_id, "index_link": default_index},
        **dcats,
        **categories_dict,
    }
    first_cat = None
    for i, name in enumerate(merged):
        if i == 0:
            first_cat = name
        buttons.data_button(
            f'{"✓️" if i == 0 else ""} {name}',
            f"gdccat {user_id} {msg_id} {name.replace(' ', '_')}",
        )
    buttons.data_button(
        "Cancel",
        f"gdccat {user_id} {msg_id} ccancel",
        position="footer",
        style=ButtonStyle.DANGER,
    )
    prompt = await send_message(
        message,
        f"<b>Select Drive Category to Clean</b>\n\n"
        f"<b>Category:</b> <code>{first_cat or 'None'}</code>\n\n"
        f"<b>Timeout:</b> 60 sec",
        buttons.build_menu(3),
    )
    start_time = time()
    bot_cache[msg_id] = [None, False, False, start_time, None]
    while time() - start_time <= 60:
        await sleep(0.5)
        if bot_cache[msg_id][1] or bot_cache[msg_id][2]:
            break
    drive_id = bot_cache[msg_id][0]
    is_cancelled = bot_cache[msg_id][1]
    cat_name = bot_cache[msg_id][4]
    if not is_cancelled:
        await delete_message(prompt)
    else:
        await edit_message(prompt, "<b>Task Cancelled</b>")
    del bot_cache[msg_id]
    return drive_id, is_cancelled, cat_name
