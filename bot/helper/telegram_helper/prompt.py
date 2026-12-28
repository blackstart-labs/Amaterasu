from asyncio import get_running_loop, TimeoutError as AsyncTimeout, wait_for

from pyrogram import StopPropagation
from pyrogram.filters import create, private, text, user
from pyrogram.handlers import CallbackQueryHandler, MessageHandler
from pyrogram.types import Message

from ...core.tg_client import TgClient
from .button_build import ButtonMaker
from .message_utils import delete_message, send_message

STOP = "wzprompt_stop"
TIMEOUT = 120
# Ahead of the /usetting input handler (-1), which would store the secret.
GROUP = -2
_waiting = {}


class PromptUnreachable(Exception):
    pass


class PmPrompt:
    def __init__(self, user_id, timeout=TIMEOUT):
        self.user_id = user_id
        self.timeout = timeout

    @staticmethod
    def _stop_filter(user_id):
        async def check(_, __, update):
            return update.data == STOP and update.from_user.id == user_id

        return create(check)

    @staticmethod
    def _buttons(extra=None):
        btns = ButtonMaker()
        for label, data in extra or ():
            btns.data_button(label, data)
        btns.data_button("Cancel", data=STOP)
        return btns.build_menu(1)

    async def _await_reply(self):
        # One prompt per user: an older one would swallow this one's answer.
        older = _waiting.get(self.user_id)
        if older is not None and not older.done():
            older.set_result(STOP)
        answer = _waiting[self.user_id] = get_running_loop().create_future()

        async def is_open(_, __, ___):
            return not answer.done()

        async def on_text(_, message):
            if not answer.done():
                answer.set_result(message.text or "")
            await delete_message(message)
            raise StopPropagation

        async def on_stop(_, query):
            if not answer.done():
                answer.set_result(STOP)
            await query.answer()
            raise StopPropagation

        still_open = create(is_open)
        h1 = TgClient.bot.add_handler(
            MessageHandler(
                on_text, filters=user(self.user_id) & text & private & still_open
            ),
            group=GROUP,
        )
        h2 = TgClient.bot.add_handler(
            CallbackQueryHandler(
                on_stop, filters=self._stop_filter(self.user_id) & still_open
            ),
            group=GROUP,
        )
        try:
            return await wait_for(answer, self.timeout)
        except AsyncTimeout:
            return None
        finally:
            if _waiting.get(self.user_id) is answer:
                del _waiting[self.user_id]
            TgClient.bot.remove_handler(*h1)
            TgClient.bot.remove_handler(*h2)

    async def ask(self, body, extra=None):
        sent = await send_message(self.user_id, body, self._buttons(extra))
        if not isinstance(sent, Message):
            raise PromptUnreachable("Start the bot in private chat first")
        try:
            return await self._await_reply()
        finally:
            await delete_message(sent)


async def ask_in_pm(user_id, body, timeout=TIMEOUT, extra=None):
    return await PmPrompt(user_id, timeout).ask(body, extra)
