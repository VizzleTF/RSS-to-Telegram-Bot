#  RSS to Telegram Bot
#  Copyright (C) 2022-2024  Rongrong <i@rong.moe>
#
#  This program is free software: you can redistribute it and/or modify
#  it under the terms of the GNU Affero General Public License as
#  published by the Free Software Foundation, either version 3 of the
#  License, or (at your option) any later version.
#
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
#  GNU Affero General Public License for more details.
#
#  You should have received a copy of the GNU Affero General Public License
#  along with this program.  If not, see <https://www.gnu.org/licenses/>.

from __future__ import annotations

from contextlib import suppress
from typing import Optional

from cachetools import TTLCache
from telethon import Button, events, types
from telethon.errors import RPCError
from telethon.utils import resolve_id

from .. import db, env
from ..i18n import ALL_LANGUAGES, get_commands_list, i18n
from . import inner
from .types import *
from .utils import (
    command_gatekeeper,
    get_callback_tail,
    get_group_migration_help_msg,
    logger,
    parse_callback_data_with_page,
    respond_to_event,
    set_bot_commands,
)


# chat id -> True: the bot added to a group may come twice (service message and participant update)
_welcomed: TTLCache = TTLCache(maxsize=256, ttl=60)


@command_gatekeeper(only_manager=False, ignore_tg_lang=True)
async def cmd_start(
    event: TypeEventCollectionMsgOrChatAction,
    *_,
    lang=None,
    chat_id: Optional[int] = None,
    **__,
):
    from . import menu_home, ui  # late import: customization imports this module

    chat_id = chat_id or event.chat_id
    if isinstance(event, TypeEventChatAction):  # added to a group, or the group became a supergroup
        if chat_id in _welcomed:
            return
        _welcomed[chat_id] = True
        if lang is None:
            adder = (
                await event.action_message.get_sender() if event.action_message else None
            )
            lang = i18n.get_fallback_l10n(getattr(adder, "lang_code", None)).lang_code
        await event.respond(  # to General
            i18n[lang]["menu_group_welcome_html"],
            parse_mode="html",
            buttons=Button.url(
                i18n[lang]["menu_btn_settings_dm"],
                ui.bot_link(f"g{resolve_id(chat_id)[0]}"),
            ),
        )
        return

    if lang is None:  # no language picker: take the one of the Telegram app
        sender = await event.get_sender()
        lang = i18n.get_fallback_l10n(getattr(sender, "lang_code", None)).lang_code
        if event.is_private:
            await db.User.update_or_create(defaults={"lang": lang}, id=chat_id)
            # a chat scope outranks the scopes of all users, so only the managers get one (their own commands);
            # the commands of the others follow the scopes and languages lazy() sets
            if event.sender_id in env.MANAGER:
                try:
                    await set_bot_commands(
                        scope=types.BotCommandScopePeer(await event.get_input_chat()),
                        lang_code="",
                        commands=get_commands_list(lang=lang, manager=True),
                    )
                except RPCError as e:
                    logger.warning(f"Failed to set the commands of {chat_id}: {e}")
    await menu_home.cmd_menu.__wrapped__(event, lang=lang, chat_id=chat_id)


@command_gatekeeper(only_manager=False)
async def cmd_lang(
    event: TypeEventCollectionMsgOrChatAction,
    *_,
    chat_id: Optional[int] = None,
    **__,
):
    chat_id = chat_id or event.chat_id
    callback_tail = get_callback_tail(event, chat_id)
    buttons, langs = inner.utils.get_lang_buttons(
        callback="set_lang", tail=callback_tail
    )
    msg = "\n".join(f"{i18n[lang]['select_lang_prompt']}" for lang in langs)
    await respond_to_event(event, msg, buttons=buttons)


@command_gatekeeper(only_manager=False)
async def callback_set_lang(
    event: TypeEventCb,
    *_,
    chat_id: Optional[int] = None,
    **__,
):  # callback data: set_lang={lang_code}
    from . import menu_home  # late import: customization imports this module

    chat_id = chat_id or event.chat_id
    lang, _ = parse_callback_data_with_page(event.data)
    if lang not in ALL_LANGUAGES:
        await event.answer(i18n[None]["action_invalid"], alert=True)
        return
    await db.User.update_or_create(defaults={"lang": lang}, id=chat_id)
    own = chat_id == event.chat_id
    # the commands of this DM only, and of a manager only (see cmd_start)
    if event.is_private and own and event.sender_id in env.MANAGER:
        await set_bot_commands(
            scope=types.BotCommandScopePeer(await event.get_input_chat()),
            lang_code="",
            commands=get_commands_list(lang=lang, manager=True),
        )
    logger.info(f"Changed language to {lang} for {chat_id}")
    if own:
        await menu_home.show_home(event, lang=lang, chat_id=chat_id)
        return
    # the language of a connected chat is the one of its posts, the menu stays in the language of the viewer
    viewer_lang = __.get("lang")
    await menu_home.show_home(
        event, lang=viewer_lang, chat_id=chat_id, toast=i18n[viewer_lang]["menu_saved"]
    )


@command_gatekeeper(only_manager=False)
async def cmd_or_callback_help(
    event: TypeEventCollectionMsgLike,
    *_,
    lang: Optional[str] = None,
    **__,
):  # callback data: help; command: /help
    msg = i18n[lang][
        "manager_help_msg_html" if event.chat_id in env.MANAGER else "help_msg_html"
    ]
    buttons = None
    if event.is_private:
        msg += "\n\n" + i18n[lang]["usage_in_channel_or_group_prompt_html"]
        # "m:h" is the menu home (command.ui)
        buttons = Button.inline(i18n[lang]["menu_btn_home"], data="m:h")
    await (
        respond_to_event(
            event, msg, parse_mode="html", link_preview=False, buttons=buttons
        )
        if isinstance(event, TypeEventMsg) or not hasattr(event, "edit")
        else event.edit(msg, parse_mode="html", link_preview=False, buttons=buttons)
    )


@command_gatekeeper(only_manager=False)
async def cmd_version(event: TypeEventMsgHint, *_, **__):
    await respond_to_event(event, env.VERSION)


@command_gatekeeper(only_manager=False)
async def callback_cancel(
    event: TypeEventCb,
    *_,
    lang: Optional[str] = None,
    **__,
):  # callback data = cancel
    await event.edit(i18n[lang]["canceled_by_user"])


@command_gatekeeper(only_manager=False, allow_in_old_fashioned_groups=True)
async def callback_get_group_migration_help(
    event: TypeEventCb,
    *_,
    **__,
):  # callback data: get_group_migration_help={lang_code}
    lang, _ = parse_callback_data_with_page(event.data)
    chat = await event.get_chat()
    if not isinstance(chat, types.Chat) or chat.migrated_to:  # already a supergroup
        with suppress(RPCError):
            await event.delete()
        return
    msg, buttons = get_group_migration_help_msg(lang)
    await event.edit(msg, buttons=buttons, parse_mode="html")


# bypassing command gatekeeper
async def callback_null(event: TypeEventCb):  # callback data = null
    await event.answer(cache_time=3600)
    raise events.StopPropagation


@command_gatekeeper(only_manager=False)
async def callback_del_buttons(
    event: TypeEventCb,
    *_,
    **__,
):  # callback data = del_buttons
    msg = await event.get_message()
    await event.answer(cache_time=3600)
    await msg.edit(buttons=None)


@command_gatekeeper(only_manager=False, allow_in_others_private_chat=False, quiet=True)
async def inline_command_constructor(
    event: TypeEventInline,
    *_,
    lang: Optional[str] = None,
    **__,
):
    query: types.UpdateBotInlineQuery = event.query
    builder = event.builder
    text = query.query.strip()
    if not text:
        await event.answer(
            switch_pm=i18n[lang]["permission_denied_input_command"],
            switch_pm_param=str(event.id),
            cache_time=3600,
            private=False,
        )
        return
    await event.answer(
        results=[builder.article(title=text, text=text)],
        cache_time=3600,
        private=False,
    )
