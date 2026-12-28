"""Clone access rules, prompts, imports and private output (v1.8.0 fixes)."""

import asyncio
import signal
from datetime import datetime
from re import compile as re_compile
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, MagicMock

import pytest
from pyrogram import StopPropagation
from pyrogram.enums import ChatType
from pyrogram.errors import FloodWait, PeerIdInvalid

from bot import bot_loop, user_data
from bot.core.tg_client import TgClient, UserSessionPool

# bot.modules registers handlers on import, and must load before task_listener.
TgClient.bot = MagicMock()
from bot.modules import auto_leech, users_settings
from bot.modules import clone as clone_module
from bot.core.config_manager import Config
from bot.helper.ext_utils import filter_utils, session_vault, settings_portal
from bot.helper.ext_utils.exceptions import TgLinkException
from bot.helper.ext_utils.session_crypt import SessionCrypt, SessionCryptError
from bot.helper.ext_utils.settings_portal import KINDS, SettingsPortal
from bot.helper.ext_utils.task_manager import check_blacklisted_keywords
from bot.helper.ext_utils.telegram_destinations import resolve_clone_destinations
from bot.helper.listeners import task_listener
from bot.helper.mirror_leech_utils.telegram_utils import clone as tg_clone
from bot.helper.telegram_helper import message_utils, prompt
from bot.helper.telegram_helper.message_utils import TgLink, TgSource

UID = 777002


def run(coro):
    return bot_loop.run_until_complete(coro)


def message(mid, chat_id=-1001, kind=ChatType.CHANNEL, **extra):
    fields = {
        "id": mid,
        "empty": False,
        "service": None,
        "media_group_id": None,
        "document": NS(file_name=f"{mid}.mkv", file_size=5),
        "caption": None,
        "text": None,
        "has_protected_content": False,
        "chat": NS(id=chat_id, type=kind, username=None),
    }
    return NS(**{**fields, **extra})


class Reader:
    """A client whose account can see ``messages``."""

    def __init__(self, *messages, error=None):
        self.messages = {m.id: m for m in messages}
        self.error = error
        self.calls = 0

    async def get_messages(self, chat_id, message_ids):
        self.calls += 1
        if self.error:
            raise self.error
        if isinstance(message_ids, int):
            return self.messages.get(message_ids, NS(empty=True))
        return [self.messages.get(i, NS(empty=True)) for i in message_ids]


@pytest.fixture
def clients(monkeypatch):
    def use(bot=None, user=None):
        monkeypatch.setattr(TgClient, "bot", bot)
        monkeypatch.setattr(TgClient, "user", user)

    return use


# --- who may read what


def test_bot_private_chats_are_never_a_clone_or_leech_source(clients):
    # Telegram ignores the peer for one-to-one chats and answers by account-wide id.
    victim_file = message(9, chat_id=555, kind=ChatType.PRIVATE)
    bot = Reader(victim_file)
    clients(bot)
    for link in (
        "tg://openmessage?user_id=555&message_id=9",
        "https://t.me/anyone/9",
    ):
        with pytest.raises(TgLinkException):
            run(TgSource.open(TgSource.parse(link), bot, None))
    clients(bot, Reader(victim_file))
    with pytest.raises(TgLinkException):
        run(message_utils.get_tg_link_message("https://t.me/anyone/9"))


def test_owner_account_chats_are_not_open_to_every_user(clients, monkeypatch):
    from pyrogram.enums import ChatMemberStatus

    monkeypatch.setattr(Config, "OWNER_ID", 1)
    member_status = ChatMemberStatus.LEFT

    def allowed(link, user_id):
        async def go():
            for fetch in (
                lambda: message_utils.get_tg_link_message(link, user_id),
                lambda: TgSource.open(
                    TgSource.parse(link), TgClient.bot, TgClient.user, user_id=user_id
                ),
            ):
                try:
                    await fetch()
                    yield True
                except TgLinkException:
                    yield False

        async def collect():
            return {result async for result in go()}

        (result,) = run(collect())  # both ways in must agree
        return result

    def use(*messages):
        owner_account = Reader(*messages)

        async def get_chat_member(_chat, _user):
            return NS(status=member_status, is_member=False)

        owner_account.get_chat_member = get_chat_member
        clients(Reader(), owner_account)

    direct = "tg://openmessage?user_id=42&message_id=5"
    use(message(5, chat_id=42, kind=ChatType.PRIVATE))
    assert allowed(direct, 1) and not allowed(direct, UID)

    group = "https://t.me/c/1/5"
    use(message(5, kind=ChatType.SUPERGROUP))
    assert allowed(group, 1) and not allowed(group, UID)
    member_status = ChatMemberStatus.MEMBER
    assert allowed(group, UID)
    use(message(5, kind=ChatType.CHANNEL))
    assert allowed(group, UID)


def test_private_dialog_link_yields_only_that_dialog(clients):
    mine = Reader(
        message(5, chat_id=42, kind=ChatType.PRIVATE),
        message(6, chat_id=43, kind=ChatType.PRIVATE),
    )
    clients(Reader())
    source = TgSource.parse("tg://openmessage?user_id=42&message_id=5-6")
    assert run(TgSource.open(source, TgClient.bot, mine)) is mine

    async def ids():
        stream = TgSource.stream(mine, source.chat, source.ids())
        return [m.id async for batch in stream for m in batch]

    assert run(ids()) == [5]


def test_range_opens_when_its_first_message_was_deleted(clients):
    bot = Reader(message(12))
    clients(bot)
    assert run(TgSource.open(TgSource.parse("https://t.me/c/1/10-20"), bot)) is bot


def test_fresh_session_loads_dialogs_before_giving_up(clients, monkeypatch):
    clients(Reader())
    mine = Reader(message(3), error=PeerIdInvalid())

    async def refresh(_chat_id, client):
        client.error = None

    monkeypatch.setattr(TgClient, "get_user_chat", refresh)
    assert run(TgSource.open(TgSource.parse("https://t.me/c/1/3"), mine)) is mine


def test_link_queries_are_accepted_but_comments_are_not():
    assert TgLink.parse("https://t.me/chan/45?single").start_id == 45
    assert TgLink.parse("https://t.me/c/1/7/45-50?thread=7").count == 6
    assert TgLink.parse("https://t.me/chan/45?single&comment=3") is None


def test_shared_clients_write_only_to_own_pm_and_bot_chats(clients, monkeypatch):
    kinds = {UID: ChatType.PRIVATE, 5: ChatType.PRIVATE, -1: ChatType.SUPERGROUP}

    async def get_chat(chat_id):
        return NS(id=chat_id, type=kinds[chat_id])

    async def bot_member(chat_id, _who):
        raise ValueError("bot is not a member")

    bot = NS(get_chat=get_chat, get_chat_member=bot_member)
    user = NS(get_chat=get_chat)
    clients(bot, user)
    dests = [(UID, None), (5, None), (-1, None)]

    def usable(client):
        return [s[0] for s in run(tg_clone.reachable_dests(client, dests, UID))[0]]

    assert usable(bot) == [UID, -1]
    assert usable(user) == [UID]
    assert usable(NS(get_chat=get_chat, own=True)) == [UID, 5, -1]


def test_passphrase_is_asked_only_when_the_bot_cannot_read(clients, monkeypatch):
    task = NS(
        user_id=UID,
        link="https://t.me/c/1/3",
        message=object(),
        _relay_from=AsyncMock(),
    )
    monkeypatch.setitem(user_data, UID, {"USER_SESSION": {"salt": ""}})
    unlock = AsyncMock(side_effect=TgLinkException("Unlock cancelled"))
    monkeypatch.setattr(clone_module.UserSession, "unlock", unlock)
    send = AsyncMock()
    monkeypatch.setattr(clone_module, "send_message", send)

    bot = Reader(message(3))
    clients(bot)
    run(clone_module.Clone._proceed_tg_clone(task))
    unlock.assert_not_awaited()
    assert task._relay_from.await_args.args[1] is bot

    owner = Reader(message(3))
    clients(Reader(), owner)
    run(clone_module.Clone._proceed_tg_clone(task))
    unlock.assert_awaited_once()
    assert owner.calls == 0 and "Unlock cancelled" in send.await_args.args[1]


# --- relay


def relay(client, dests, ids=(1, 2, 3), total=3, first_id=1):
    class Stream:
        async def units(self):
            for mid in ids:
                yield [message(mid)]

    listener = NS(is_cancelled=False, size=0, subname="", subsize=0, proceed_count=0)
    worker = tg_clone.TelegramClone(
        listener, client, Stream(), dests, total, first_id=first_id
    )
    asyncio.run(worker.relay())
    return worker


def test_one_failing_destination_does_not_starve_the_others():
    sent = []

    class Client:
        async def copy_message(self, chat_id, message_id, **_kwargs):
            if chat_id == -1:
                raise ValueError("boom")
            sent.append((chat_id, message_id))
            return NS(id=1, chat=NS(id=chat_id, username="dst"))

    worker = relay(Client(), [(-1, None), (-2, None)])
    assert sent == [(-2, 1), (-2, 2), (-2, 3)]
    assert (worker.copied, worker.failures, worker.finished) == (3, 3, True)


def test_long_flood_wait_stops_the_clone_and_says_why():
    class Client:
        async def copy_message(self, **_kwargs):
            raise FloodWait(5000)

    worker = relay(Client(), [(-1, None)])
    assert not worker.copied and not worker.finished
    assert "5000" in worker.problem


def test_progress_counts_filtered_messages_and_plain_chats_get_no_source_topic():
    seen = {}

    class Client:
        async def copy_message(self, chat_id, **kwargs):
            seen.update(kwargs)
            return NS(id=1, chat=NS(id=chat_id, username=None))

    worker = relay(Client(), [(-1, None)], ids=(150,), total=100, first_id=101)
    assert worker.listener.proceed_count == 50
    assert seen["message_thread_id"] == 0


def test_filter_everything_keeps_stickers_and_accepts_number_patterns():
    sticker = message(1, document=None, media="sticker")
    assert filter_utils.MessageFilter().keep(sticker)
    assert not filter_utils.MessageFilter("med").keep(sticker)
    assert filter_utils.compile_pattern(1080, "-mn").search("a.1080p")


@pytest.mark.skipif(not hasattr(signal, "setitimer"), reason="needs POSIX timers")
def test_runaway_pattern_is_interrupted():
    before = signal.getsignal(signal.SIGALRM)
    with pytest.raises(ValueError, match="simplify"):
        filter_utils.safe_search(re_compile("(a+)+$"), "a" * 60 + "!")
    assert signal.getsignal(signal.SIGALRM) is before


def test_clone_settings_names_work_with_ud():
    saved = {"My Films": "-1005|3"}
    assert resolve_clone_destinations("my films", [], saved) == [(-1005, 3)]


# --- prompts and sessions


class FakeBot:
    def __init__(self):
        self.handlers = []

    def add_handler(self, handler, group=0):
        self.handlers.append((group, handler))
        return handler, group

    def remove_handler(self, handler, group=0):
        self.handlers.remove((group, handler))


def test_new_prompt_replaces_the_old_and_keeps_the_secret_from_other_handlers(
    clients, monkeypatch
):
    bot = FakeBot()
    clients(bot)
    monkeypatch.setattr(prompt, "delete_message", AsyncMock())

    async def scenario():
        first = asyncio.ensure_future(prompt.PmPrompt(UID)._await_reply())
        await asyncio.sleep(0)
        second = asyncio.ensure_future(prompt.PmPrompt(UID)._await_reply())
        assert await first == prompt.STOP
        on_text = next(h for _, h in bot.handlers if type(h).__name__ == "MessageHandler")
        assert all(group < -1 for group, _ in bot.handlers)
        with pytest.raises(StopPropagation):
            await on_text.callback(None, NS(text="hunter2 hunter2"))
        assert await second == "hunter2 hunter2"

    run(scenario())
    assert not bot.handlers and not prompt._waiting


def test_pool_counts_clients_that_are_still_starting(monkeypatch):
    monkeypatch.setattr(Config, "USER_SESSION_MAX_CLIENTS", 1)
    gate = asyncio.Event()

    async def build(_uid, _session):
        await gate.wait()
        return NS(stop=AsyncMock())

    monkeypatch.setattr(
        UserSessionPool, "_build", classmethod(lambda cls, u, s: build(u, s))
    )

    async def scenario():
        first = asyncio.ensure_future(UserSessionPool.acquire(1, AsyncMock()))
        await asyncio.sleep(0.01)
        with pytest.raises(TgLinkException):
            await asyncio.wait_for(UserSessionPool.acquire(2, AsyncMock()), 1)
        gate.set()
        await first
        await UserSessionPool.stop_all()

    run(scenario())


def test_rejected_session_is_not_saved_and_old_one_is_kept(clients, monkeypatch):
    clients()
    monkeypatch.setitem(user_data, UID, {"USER_SESSION": "old"})
    monkeypatch.setattr(
        users_settings, "ask_in_pm", AsyncMock(side_effect=["long passphrase", "A" * 351])
    )
    monkeypatch.setattr(users_settings, "send_message", AsyncMock())
    monkeypatch.setattr(users_settings, "update_user_settings", AsyncMock())
    save = AsyncMock()
    monkeypatch.setattr(users_settings.database, "update_user_data", save)
    monkeypatch.setattr(
        UserSessionPool, "_build", AsyncMock(side_effect=TgLinkException("AuthKeyInvalid"))
    )

    async def scenario():
        await users_settings.set_user_session(None, NS(from_user=NS(id=UID)))

    run(scenario())
    run(settle())
    assert user_data[UID] == {"USER_SESSION": "old"}
    assert not session_vault.vault.has(UID)
    save.assert_not_awaited()


async def settle():
    others = [t for t in asyncio.all_tasks() if t is not asyncio.current_task()]
    if others:
        await asyncio.wait(others, timeout=5)


# --- import


def test_records_cannot_choose_an_expensive_or_broken_kdf():
    record, _ = run(SessionCrypt.seal("pass", UID, "x"))
    for bad in ({"p": 10**6}, {"n": 0}, {"n": 3}, {"salt": None}, {"n": "x"}):
        with pytest.raises(SessionCryptError):
            run(SessionCrypt.unseal("pass", UID, {**record, **bad}))
    with pytest.raises(SessionCryptError):
        run(SessionCrypt.unseal("pass", UID, "not a record"))


def test_import_takes_only_known_settings_of_the_right_type(monkeypatch):
    from json import dumps

    monkeypatch.setattr(settings_portal.database, "update_user_data", AsyncMock())
    monkeypatch.setitem(user_data, UID, {})
    body = {
        "maxtask": 999,
        "USER_SESSION": {"salt": ""},
        "BLACKLISTED_KEYWORDS": [1],
        "CLONE_FILTERS": "x",
        "BOT_PM": 1,
        "LEECH_PREFIX": "ok",
    }
    record, _ = run(SessionCrypt.seal("p", SessionCrypt.AAD_EXPORT, dumps(body)))
    record["kind"] = SettingsPortal.KIND
    taken, refused = run(SettingsPortal.restore(UID, dumps(record), "p"))
    assert taken == 1 and len(refused) == 5
    assert user_data[UID] == {"LEECH_PREFIX": "ok"}
    with pytest.raises(settings_portal.PortalError):
        SettingsPortal._envelope(dumps({**record, "v": "abc"}))


def test_every_user_setting_is_portable_or_deliberately_blocked():
    # A new /usetting option must be added to settings_portal.PORTABLE.
    assert not set(users_settings.user_settings_text) - set(KINDS) - SettingsPortal.BLOCKED


# --- /usetting


def test_forged_callback_cannot_grant_sudo(monkeypatch):
    monkeypatch.setitem(user_data, UID, {})
    query = NS(
        from_user=NS(id=UID, mention="u"),
        message=NS(),
        data=f"userset {UID} tog SUDO t",
        answer=AsyncMock(),
    )

    async def scenario():
        await users_settings.edit_user_settings(None, query)

    run(scenario())
    run(settle())
    assert user_data[UID] == {}
    query.answer.assert_awaited_once()


def test_clone_destinations_are_stored_with_string_names(monkeypatch):
    monkeypatch.setitem(user_data, UID, {})
    monkeypatch.setattr(users_settings, "delete_message", AsyncMock())
    monkeypatch.setattr(users_settings.database, "update_user_data", AsyncMock())

    async def scenario():
        await users_settings.set_option(
            None,
            NS(from_user=NS(id=UID), text="{1: -1005, 'Me': 'pm'}"),
            "CLONE_DUMP_CHATS",
            AsyncMock(),
        )

    run(scenario())
    run(settle())
    assert user_data[UID]["CLONE_DUMP_CHATS"] == {"1": "-1005", "Me": str(UID)}


# --- blacklist, auto-leech, private output


def test_blacklist_word_ends_at_any_punctuation():
    listener = NS(blacklisted_keywords=["hdcam"], name="", link="")

    def hit(text):
        return run(check_blacklisted_keywords(listener, text))[0]

    assert hit("magnet:?xt=urn:btih:ab&dn=HDCAM&tr=x")
    assert hit("Film,HDCAM,2024") and hit("Film{HDCAM}")
    assert not hit("xhdcamx")


def test_auto_leech_task_ids_never_match_another_message(monkeypatch):
    monkeypatch.setattr(Config, "AUTO_LEECH", True)
    monkeypatch.setattr(Config, "AUTO_LEECH_CHATS", "")
    monkeypatch.setitem(user_data, UID, {"USER_AUTO_LEECH": True})
    monkeypatch.setattr(auto_leech.CustomFilters, "authorized", AsyncMock(return_value=True))
    monkeypatch.setattr(auto_leech.CustomFilters, "blacklisted", AsyncMock(return_value=False))
    leech = AsyncMock()
    monkeypatch.setattr(auto_leech, "leech", leech)
    post = NS(id=12, text="https://x.example/a.mkv", from_user=NS(id=UID), chat=NS(id=-1))
    run(auto_leech.auto_leech_listener(None, post))
    task_id = str(leech.await_args.args[1].task_id)
    assert task_id != "121" and task_id.startswith("12")


def test_private_output_keeps_the_clone_report_out_of_the_group(monkeypatch):
    send = AsyncMock()
    monkeypatch.setattr(task_listener, "send_message", send)
    monkeypatch.setattr(Config, "INCOMPLETE_TASK_NOTIFIER", False)
    monkeypatch.setattr(Config, "INC_TASK_RESUME", False)
    group = NS(date=datetime.now(), link="", id=1, chat=NS(id=-1))
    # Stop right after the report: the cleanup that follows is shared code.
    task = NS(
        is_tg_clone=True, private_output=True, bot_pm=False, is_super_chat=True,
        name="x", size=0, mode=("a", "b"), message=group, user_id=UID, tag="me",
        is_merge=False, seed=True, up_dir="", mid="m",
        clone_stats={
            "copied": 1, "asked": 2, "dests": 1, "dropped": 0, "failed": 0,
            "dead": [], "restricted": [7],
            "link": "tg://openmessage?user_id=1&message_id=7", "stopped": "",
        },
    )
    monkeypatch.setattr(task_listener, "clean_target", AsyncMock())
    monkeypatch.setattr(task_listener, "start_from_queued", AsyncMock())
    run(task_listener.TaskListener.on_upload_complete(task, "https://t.me/d/1", 1, 1, "T"))
    (pm, pm_text, _), (chat, chat_text, _) = (c.args for c in send.await_args_list)
    assert pm == UID and chat is group
    assert "tg://openmessage?user_id=1&amp;message_id=7<" in pm_text
    assert "openmessage" not in chat_text


def test_private_output_file_list_points_at_the_pm_copy(clients):
    from bot.helper.mirror_leech_utils.upload_utils.telegram_uploader import (
        TelegramUploader,
    )

    bot = NS(copy_message=AsyncMock(return_value=NS(id=70)), delete_messages=AsyncMock())
    clients(bot)
    entry = {"chat_id": -1, "msg_id": 5, "link": "https://t.me/c/1/5", "file_": "a"}
    uploader = NS(
        _private_output=True, _bot_pm=False, _user_session=False, _is_private=False,
        _upload_seq=[entry], _get_additional_copy_destinations=list,
        _listener=NS(
            user_id=UID, up_dest="", pm_msg=None, chat_thread_id=None, is_cancelled=False
        ),
    )
    run(TelegramUploader._sequence_copies(uploader, NS(id=-1)))
    assert entry["link"] == f"https://t.me/pm/{UID}/70"
    bot.delete_messages.assert_awaited_once_with(chat_id=-1, message_ids=5)


def test_saving_user_settings_leaves_the_stored_terabox_cookie_alone(monkeypatch):
    from bot.helper.ext_utils.db_handler import DbManager

    monkeypatch.setitem(user_data, UID, {"TERABOX_COOKIE": "terabox_cookies/1.txt", "A": 1})
    db, users = DbManager(), MagicMock()
    db._return, users.update_one = False, AsyncMock()
    db.db = NS(users=MagicMock(__getitem__=lambda *_: users))
    run(db.update_user_data(UID))
    merged = users.update_one.await_args.args[1][0]["$replaceRoot"]["newRoot"]
    assert merged["$mergeObjects"][1] == {"$literal": {"A": 1}}
