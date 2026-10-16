#  RSS to Telegram Bot
#  Copyright (C) 2026  RSStT contributors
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

"""
Feeds in the button menu: unsubscribing from a feed (S10), all feeds at once (S11) and the text inputs of a feed
card (title, hashtags, interval) and of the OPML import.
"""

from __future__ import annotations

from typing import Optional

from telethon import Button

from .. import db
from ..i18n import i18n
from . import customization, inner, opml, ui
from .types import *
from .utils import escape_html

INTERVAL_MAX = 2**15 - 1  # Sub.interval and User.interval are SMALLINT


async def _get_sub(sub_id: int, chat_id: int) -> Optional[db.Sub]:
    # chat_id is checked by the gatekeeper: no sub of another chat
    return await db.Sub.get_or_none(id=sub_id, user_id=chat_id).prefetch_related(
        "feed", "user"
    )


@ui.op("us")
async def op_unsub_ask(
    event: TypeEventCb, args, page, *, lang, chat_id, tail
):  # us=<sub>|<page>
    sub = await _get_sub(int(args[0]), chat_id)
    if sub is None:
        await event.answer(i18n[lang]["subscription_not_exist"], alert=True)
        return
    await ui.show(
        event,
        i18n[lang]["menu_unsub_confirm_html"] % escape_html(sub.title or sub.feed.title),
        ui.grid(
            (
                ui.btn(
                    i18n[lang]["menu_btn_unsub_yes"],
                    "uy",
                    sub.id,
                    page=page,
                    tail=tail,
                    style="danger",
                ),
                Button.inline(i18n[lang]["menu_btn_no"], f"set={sub.id}|{page}{tail}"),
            )
        ),
    )


@ui.op("uy")
async def op_unsub_yes(
    event: TypeEventCb, args, page, *, lang, chat_id, tail
):  # uy=<sub>|<page>
    result = await inner.sub.unsubs(chat_id, sub_ids=(int(args[0]),), lang=lang)
    if not result["success_count"]:  # e.g. a double tap
        await event.answer(i18n[lang]["subscription_not_exist"], alert=True)
        return
    await event.answer(i18n[lang]["menu_toast_done"])
    await customization.cmd_set_or_callback_get_set_page.__wrapped__(
        event, lang=lang, page=page, chat_id=chat_id
    )


async def mass_screen(chat_id: int, *, lang: Optional[str], tail: str) -> tuple[str, ui.Buttons]:
    """S11: settings and actions for all feeds of a chat at once."""
    l10n = i18n[lang]
    chat = await inner.chats.get_chat(chat_id) if chat_id < 0 else None
    text = l10n["menu_mass_html"] % await inner.utils.count_sub(chat_id)
    return text, ui.grid(
        (
            Button.inline(l10n["menu_btn_default_format"], f"set_default{tail}"),
            Button.inline(
                l10n["menu_btn_default_interval"], f"set_default=interval{tail}"
            ),
        ),
        (
            Button.inline(l10n["menu_btn_pause_some"], f"get_deactivate_page|1{tail}"),
            Button.inline(l10n["menu_btn_resume_some"], f"get_activate_page|1{tail}"),
        ),
        ui.btn(l10n["menu_btn_all_to_topic"], "mt", tail=tail)
        if chat is not None and chat.forum
        else None,
        Button.inline(
            inner.customization.FALLBACK_TO_USER_DEFAULT_EMOJI
            + l10n["reset_all_button"],
            f"reset_all_confirm{tail}",
        ),
        (
            ui.btn(l10n["menu_btn_export"], "ex", tail=tail),
            ui.btn(l10n["menu_btn_import"], "im", tail=tail),
        ),
        ui.btn(l10n["menu_btn_unsub_all"], "ua", tail=tail, style="danger"),
        ui.btn(l10n["menu_btn_back"], "h", tail=tail),
    )


@ui.op("ma")
async def op_mass(event: TypeEventCb, args, page, *, lang, chat_id, tail):
    await ui.show(event, *await mass_screen(chat_id, lang=lang, tail=tail))


@ui.op("ua")
async def op_unsub_all_ask(event: TypeEventCb, args, page, *, lang, chat_id, tail):
    count = await inner.utils.count_sub(chat_id)
    if not count:
        await event.answer(i18n[lang]["no_subscription"], alert=True)
        return
    await ui.show(
        event,
        escape_html(i18n[lang]["menu_unsub_all_confirm"] % count),
        ui.grid(
            (
                # the old callback: it sends an OPML backup first
                Button.inline(
                    i18n[lang]["unsub_all_confirm"], f"unsub_all{tail}", style="danger"
                ),
                ui.btn(i18n[lang]["menu_btn_no"], "ma", tail=tail),
            )
        ),
    )


@ui.op("ex")
async def op_export(event: TypeEventCb, args, page, *, lang, chat_id, tail):
    if not await inner.utils.have_subs(chat_id):
        await event.answer(i18n[lang]["no_subscription"], alert=True)
        return
    await opml.cmd_export.__wrapped__(event, lang=lang, chat_id=chat_id)


@ui.op("im")
async def op_import(event: TypeEventCb, args, page, *, lang, chat_id, tail):
    await ui.ask_input(
        event, "opml", 0, lang=lang, chat_id=chat_id, tail=tail, page=page
    )


async def _show_sub(event: TypeEventMsg, p: ui.Pending, sub: db.Sub, *, lang) -> None:
    text, buttons = await customization.render_sub_card(
        sub, lang=lang, page=p.page, tail=p.tail
    )
    await ui.replace_card(event, p, text, buttons, lang=lang)


@ui.input_field("t", prompt="menu_in_title", placeholder="menu_in_title_ph")
async def input_title(
    event: TypeEventMsg, text: str, p: ui.Pending, *, lang, chat_id
) -> Optional[str]:  # arg: sub id
    sub = await _get_sub(p.arg, chat_id)
    if sub is None:
        return i18n[lang]["subscription_not_exist"]
    await inner.customization.set_sub_title(sub, None if text == "-" else text[:1024])
    await _show_sub(event, p, sub, lang=lang)


@ui.input_field("h", prompt="menu_in_hashtags", placeholder="menu_in_hashtags_ph")
async def input_hashtags(
    event: TypeEventMsg, text: str, p: ui.Pending, *, lang, chat_id
) -> Optional[str]:  # arg: sub id
    sub = await _get_sub(p.arg, chat_id)
    if sub is None:
        return i18n[lang]["subscription_not_exist"]
    try:
        await inner.customization.set_sub_hashtags(
            sub, None if text == "-" else inner.utils.parse_hashtags(text)
        )
    except inner.customization.TooManyHashtagsError:
        return i18n[lang]["set_hashtags_failure_too_many"]
    await _show_sub(event, p, sub, lang=lang)


@ui.input_field("i", prompt="menu_in_interval", placeholder="menu_in_interval_ph")
async def input_interval(
    event: TypeEventMsg, text: str, p: ui.Pending, *, lang, chat_id
) -> Optional[str]:  # arg: sub id, 0 for the default interval of the chat
    if not (text.isascii() and text.isdigit()):
        return i18n[lang]["menu_err_not_int"]
    interval = int(text)
    minimal_interval = db.EffectiveOptions.minimal_interval
    if interval < minimal_interval:
        return i18n[lang]["set_interval_failure_too_small_html"] % minimal_interval
    if interval > INTERVAL_MAX:
        return i18n[lang]["menu_err_value_range"]
    if not p.arg:
        user, _ = await db.User.get_or_create(id=chat_id, defaults={"lang": "null"})
        await inner.customization.set_interval(user, interval)
        card, buttons = await customization.render_default_card(
            user, lang=lang, tail=p.tail
        )
        await ui.replace_card(event, p, card, buttons, lang=lang)
        return None
    sub = await _get_sub(p.arg, chat_id)
    if sub is None:
        return i18n[lang]["subscription_not_exist"]
    await inner.customization.set_interval(sub, interval)
    await _show_sub(event, p, sub, lang=lang)


@ui.input_field("opml", prompt="menu_in_opml", placeholder="menu_in_opml_ph", files=True)
async def input_opml(
    event: TypeEventMsg, text: str, p: ui.Pending, *, lang, chat_id
) -> Optional[str]:
    file = event.message.file
    if file is None or not (file.name or "").lower().endswith(".opml"):
        return i18n[lang]["menu_err_need_opml"]
    await opml.opml_import.__wrapped__(event, lang=lang, chat_id=chat_id)
