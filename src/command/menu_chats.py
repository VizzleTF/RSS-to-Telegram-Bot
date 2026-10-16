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
Channels, groups and forum topics in the button menu.

Screens: S5 connected chats, S6 connecting a chat (RequestPeer), S7 topic picker, S8t feeds by topic with the list
of a topic and the pull list, S12 disconnecting a chat, S18 notifications in the DM. System handlers without the
gatekeeper: membership of the bot (``on_bot_membership``) and topic service messages (``on_topic_action``).
"""

from __future__ import annotations

import asyncio
from collections import Counter
from collections.abc import Awaitable, Callable, Iterable
from contextlib import suppress
from typing import Optional

from cachetools import TTLCache
from telethon import Button
from telethon.errors import (
    BadRequestError,
    ChatAdminRequiredError,
    InputUserDeactivatedError,
    PeerIdInvalidError,
    RightForbiddenError,
    RPCError,
    UserIsBlockedError,
)
from telethon.tl import types
from telethon.utils import get_peer_id, resolve_id
from tortoise.expressions import Q

from .. import db, env
from ..i18n import i18n
from . import customization, inner, menu_home, menu_subs, ui
from .inner.chats import (
    KIND_CHANNEL,
    KIND_FORUM,
    STATUS_LOST,
    STATUS_NO_RIGHTS,
    STATUS_OK,
    TOPIC_CLOSED,
    TOPIC_DELETED,
    TOPIC_OPEN,
)
from .types import *
from .utils import (
    command_gatekeeper,
    escape_html,
    forget_self_admin,
    get_callback_tail,
    get_group_migration_help_msg,
    is_self_admin,
    is_user_admin,
    leave_chat,
    logger,
    respond_to_event,
    tail_for,
)

chats = inner.chats

CHATS_PER_PAGE = 8
TOPICS_PER_PAGE = 10
SUBS_PER_PULL_PAGE = 10
MAX_TOPIC_ROWS = 90  # Telegram takes at most 100 buttons in a keyboard
ADDED_NOTE_DELAY = 3  # seconds: a chat connected through RequestPeer right now says so itself

# RequestPeer button_id: (message id of the card << 3) | flags
PEER_CHANNEL, PEER_GROUP, PEER_FROM_CARD = 1, 2, 4
_PEER_RIGHTS = {  # the same rights as ui.bot_link() asks for
    PEER_CHANNEL: dict(post_messages=True, edit_messages=True, delete_messages=True),
    PEER_GROUP: dict(manage_topics=True, delete_messages=True),
}

_PRESENT = (
    types.ChannelParticipantAdmin,
    types.ChannelParticipantCreator,
    types.ChannelParticipant,
    types.ChannelParticipantSelf,
)

_notified: TTLCache = TTLCache(maxsize=1024, ttl=86400)  # (kind, chat_id[, sub_id]) -> True
_just_linked: TTLCache = TTLCache(maxsize=256, ttl=60)  # chat_id -> True: connected through RequestPeer


def _bare(chat_id: int) -> int:
    return resolve_id(chat_id)[0]


def _norm(topic_id: Optional[int]) -> int:
    """A topic id as the menu passes it: 0 for General."""
    return topic_id if topic_id and topic_id > 1 else 0


_cut = inner.utils.cut_text


def _pairs(buttons: list) -> list[tuple]:
    return [tuple(buttons[i : i + 2]) for i in range(0, len(buttons), 2)]


def _pager(page: int, pages: int, callback: str, *, lang: Optional[str], tail: str = "") -> Optional[tuple]:
    if pages <= 1:
        return None
    return tuple(inner.utils.get_page_buttons(page, pages, callback, lang=lang, tail=tail))


async def _chat_info(chat_id: int) -> tuple[str, int]:
    """(title, kind) of a chat: from the registry, which still knows a chat the bot was removed from."""
    link = await chats.ChatLink.filter(chat_id=chat_id).first()
    if link is not None:
        return link.title, link.kind
    chat = await chats.get_chat(chat_id)
    return (chat.title, chats.kind_of(chat)) if chat else (str(chat_id), chats.KIND_GROUP)


async def _get_sub(sub_id: int, chat_id: int) -> Optional[db.Sub]:
    # chat_id is checked by the gatekeeper: no sub of another chat
    return await db.Sub.get_or_none(id=sub_id, user_id=chat_id).prefetch_related("feed", "user")


async def _topic_label(chat_id: int, topic_id: Optional[int], lang: Optional[str]) -> str:
    return await chats.topic_label(chat_id, topic_id, lang) or i18n[lang]["menu_topic_general"]


async def _topic_state(event: TypeEventCb, chat_id: int, topic_id: int, lang: Optional[str]) -> Optional[int]:
    """The state of a topic to put feeds into; None (and an alert) if it is gone."""
    if topic_id <= 1:
        return TOPIC_OPEN
    try:
        return await chats.validate_topic(chat_id, topic_id)
    except chats.TopicInvalid:
        await event.answer(i18n[lang]["menu_toast_topic_deleted"], alert=True)
        return None


async def _create_topic(event: TypeEventCb, chat_id: int, title: str, lang: Optional[str]) -> Optional[int]:
    try:
        return await chats.create_topic(chat_id, title)
    # caught here: in the gatekeeper ChatAdminRequiredError would look like a lost chat and pause all its subs
    except (ChatAdminRequiredError, RightForbiddenError):
        await event.answer(i18n[lang]["menu_toast_need_manage_topics"], alert=True)
        return None


# ---------------------------------------------------------------- S5 chats


async def chats_screen(user_id: int, page: int, *, lang: Optional[str]) -> tuple[str, ui.Buttons]:
    """S5: the chats a user has connected."""
    l10n = i18n[lang]
    links, pages = await chats.list_links(user_id, page, CHATS_PER_PAGE)
    page = min(max(page, 1), max(pages, 1))
    counts = Counter(
        await db.Sub.filter(user_id__in=[link.chat_id for link in links]).values_list("user_id", flat=True)
    )
    rows = []
    for link in links:
        name = _cut(link.title)
        if link.status == STATUS_LOST:  # nothing to open: the bot is not there
            rows.append(ui.btn(l10n["menu_chat_row_lost"] % name, "rm", _bare(link.chat_id), page))
            continue
        text = (
            l10n["menu_chat_row_no_rights"] % name
            if link.status == STATUS_NO_RIGHTS
            else f"{'📣' if link.kind == KIND_CHANNEL else '👥'} {name}"
            f"{' 💬' if link.kind == KIND_FORUM else ''} · {counts[link.chat_id]}"
        )
        rows.append(ui.btn(text, "h", tail=tail_for(link.chat_id)))
    text = l10n["menu_chats_html"]
    if not links:
        text += "\n\n" + escape_html(l10n["menu_chats_empty"])
    return text, ui.grid(
        *rows,
        _pager(page, pages, ui.cb("c"), lang=lang),
        (
            ui.btn(l10n["menu_btn_add_channel"], "pc", style="primary"),
            ui.btn(l10n["menu_btn_add_group"], "pg"),
        ),
        ui.btn(l10n["menu_btn_home"], "h"),
    )


@ui.op("c")
async def op_chats(event: TypeEventCb, args, page, *, lang, chat_id, tail):  # c|<page>
    if not event.is_private:
        await event.answer(i18n[lang]["menu_peer_dm_only"], alert=True)
        return
    user_id = event.sender_id
    if user_id in env.MANAGER and not await chats.ChatLink.filter(user_id=user_id).exists():
        await chats.backfill_links(user_id)  # chats with subs made before the registry existed
    await ui.show(event, *await chats_screen(user_id, page, lang=lang))


@ui.op("rm")
async def op_forget(event: TypeEventCb, args, page, *, lang, chat_id, tail):  # rm=<bare>[,<page of S5>]
    # only the own row: the registry is navigation, the chat and its subs stay
    await chats.unlink_chat(-(10**12 + int(args[0])), user_id=event.sender_id)
    toast = i18n[lang]["menu_toast_forgotten"]
    if len(args) > 1:  # from S5
        await ui.show(event, *await chats_screen(event.sender_id, int(args[1]), lang=lang), toast=toast)
        return
    await event.answer(toast)  # from a notification: keep its text, drop the buttons
    with suppress(RPCError):
        await (await event.get_message()).edit(buttons=None)


# ---------------------------------------------------------------- S6 RequestPeer


def request_peer_id(msg_id: int, kind: int, from_card: bool) -> int:
    """button_id of a RequestPeer button: the kind of chat and the preview card to subscribe from."""
    # shortcut: button_id is int32, so the card id fits only while bot DM message ids < 2**28
    if msg_id >= 2**28:
        return kind
    return (msg_id << 3) | kind | (PEER_FROM_CARD if from_card else 0)


def peer_keyboard(button_id: int, *, lang: Optional[str]) -> types.ReplyKeyboardMarkup:
    """The reply keyboard with the native chat picker; Telegram makes the bot an admin with the rights asked."""
    l10n = i18n[lang]
    is_channel = bool(button_id & PEER_CHANNEL)
    rights = types.ChatAdminRights(**_PEER_RIGHTS[PEER_CHANNEL if is_channel else PEER_GROUP])
    peer_type = (
        types.RequestPeerTypeBroadcast(bot_admin_rights=rights)
        if is_channel
        else types.RequestPeerTypeChat(bot_admin_rights=rights)  # forum not passed: forums are fine too
    )
    pick = types.InputButtonTypeRequestPeer(
        button_id=button_id,
        peer_type=peer_type,
        max_quantity=1,
        name_requested=True,
        username_requested=True,
    )
    return types.ReplyKeyboardMarkup(
        rows=[
            types.KeyboardButtonRow(
                [types.KeyboardButton(l10n["menu_btn_pick_channel" if is_channel else "menu_btn_pick_group"], pick)]
            ),
            types.KeyboardButtonRow([types.KeyboardButton(l10n["menu_btn_cancel"], types.ButtonTypeDefault())]),
        ],
        resize=True,
        single_use=True,
        placeholder=l10n["menu_peer_ph"],
    )


async def _request_peer(event: TypeEventCb, args, *, lang, kind: int) -> None:  # pc[=1], pg[=1]
    if not event.is_private:
        await event.answer(i18n[lang]["menu_peer_dm_only"], alert=True)
        return
    bid = request_peer_id(event.message_id, kind, args == ["1"])
    await event.answer()
    await event.respond(
        i18n[lang]["menu_peer_channel_html" if kind == PEER_CHANNEL else "menu_peer_group_html"],
        buttons=peer_keyboard(bid, lang=lang),
        parse_mode="html",
    )


@ui.op("pc")
async def op_peer_channel(event: TypeEventCb, args, page, *, lang, chat_id, tail):
    await _request_peer(event, args, lang=lang, kind=PEER_CHANNEL)


@ui.op("pg")
async def op_peer_group(event: TypeEventCb, args, page, *, lang, chat_id, tail):
    await _request_peer(event, args, lang=lang, kind=PEER_GROUP)


@command_gatekeeper(only_manager=False)
async def on_requested_peer(
    event: TypeEventChatAction,
    *_,
    lang: Optional[str] = None,
    chat_id: Optional[int] = None,
    **__,
):  # a chat picked with the keyboard of S6
    if not event.is_private:
        return
    l10n = i18n[lang]
    user_id = event.chat_id  # RequestPeer works only in the DM with the bot
    action: types.MessageActionRequestedPeerSentMe = event.action_message.action
    bid = action.button_id
    peer = action.peers[0] if action.peers else None
    if isinstance(peer, types.RequestedPeerChat):  # an old-fashioned group
        msg, _ = get_group_migration_help_msg(lang)
        await event.respond(msg, buttons=Button.clear(), parse_mode="html")
        return
    if not isinstance(peer, types.RequestedPeerChannel):
        return
    target = get_peer_id(types.PeerChannel(peer.channel_id))
    tail = tail_for(target)
    title = peer.title or str(target)
    chats.forget_chat(target)
    forget_self_admin(target)  # the bot may have been added a moment ago
    chat = await chats.get_chat(target) if await is_self_admin(target) is not None else None
    if chat is None:
        # shortcut: the reply keyboard is not removed here (it cannot share a message with inline buttons);
        # it is single_use, and handy to pick the chat again once the bot is there
        link_kind = "startchannel" if bid & PEER_CHANNEL else "startgroup"
        await ui.show(
            event,
            l10n["menu_peer_bot_missing_html"] % escape_html(title),
            ui.grid(
                (
                    Button.url(l10n["menu_btn_add_bot"], ui.bot_link(kind=link_kind)),
                    ui.btn(l10n["menu_btn_check"], "h", tail=tail),
                )
            ),
            edit=False,
        )
        return
    if not (await is_user_admin(target, user_id))[0]:
        await ui.show(event, escape_html(l10n["menu_peer_not_admin"] % title), Button.clear(), edit=False)
        return
    state = await db.User.get_or_none(id=target).values_list("state", flat=True)
    if state is not None and state < 0 and user_id not in env.MANAGER:  # banned by a manager: the gatekeeper rule
        await ui.show(event, escape_html(l10n["permission_denied_no_permission"]), Button.clear(), edit=False)
        return
    status = STATUS_OK if chats.can_post(chat) else STATUS_NO_RIGHTS
    await chats.link_chat(user_id, target, chat.title, chats.kind_of(chat), status)
    await db.User.get_or_create(id=target, defaults={"lang": lang or "null"})
    _just_linked[target] = True
    await ui.show(event, escape_html(l10n["menu_peer_connected"] % chat.title), Button.clear(), edit=False)

    card = await env.bot.get_messages(user_id, ids=bid >> 3) if bid & PEER_FROM_CARD else None
    if url := ui.card_url(card):  # picked from a preview card (S3): subscribe the chat to its feed
        sub, err = await menu_home.subscribe_url(target, url, lang=lang)
        if err:
            await ui.show(event, escape_html(err), edit=False)
            return
        text, buttons = await menu_home.done_card(sub, lang=lang, dm_chat_id=user_id)
        try:
            await env.bot.edit_message(
                user_id, card.id, text, buttons=buttons, parse_mode="html", link_preview=False
            )
        except BadRequestError:  # the card is gone or too old to edit
            await ui.show(event, text, buttons, edit=False)
        return
    text, buttons = await menu_home.home_screen(lang=lang, chat_id=target, viewer_id=user_id, in_chat_id=user_id)
    await ui.show(event, text, buttons, edit=False)


# ---------------------------------------------------------------- S7 topic picker


async def topic_picker(
    event: TypeEventCb,
    *,
    lang: Optional[str],
    chat_id: int,
    tail: str,
    mode: str,
    sub_id: int,
    page: int,
) -> tuple[str, ui.Buttons]:
    """
    S7: choose a topic for a sub ('sub'), for new feeds ('def', sub_id 0) or for all feeds of the chat ('all').

    :raises ValueError: not a forum, or no such sub in the chat
    """
    l10n = i18n[lang]
    chat = await chats.get_chat(chat_id) if chat_id < 0 else None
    if chat is None or not chat.forum:
        raise ValueError(f"{chat_id} is not a forum")
    sub = None
    if mode == "sub":
        sub = await _get_sub(sub_id, chat_id)
        if sub is None:
            raise ValueError(f"No sub {sub_id} in {chat_id}")
        current = _norm(sub.message_thread_id)
    elif mode == "def":
        user = await db.User.get_or_none(id=chat_id)
        current = _norm(user.default_message_thread_id if user else None)
    else:
        current = None  # the feeds may be anywhere

    def data(tid: int) -> str:
        return ui.cb("mt", tid, tail=tail) if mode == "all" else ui.cb("ts", sub_id, tid, tail=tail)

    general = l10n["menu_topic_general"]
    # (topic id, button text, plain name)
    items = [(0, general, general)] + [
        (t.topic_id, chats.topic_button_text(t), t.title or str(t.topic_id)) for t in await chats.known_topics(chat_id)
    ]
    pages = -(-len(items) // TOPICS_PER_PAGE)
    page = min(max(page, 1), pages)
    buttons = [
        ui.disabled(f"✓ {name}") if tid == current else Button.inline(text, data(tid))
        for tid, text, name in items[(page - 1) * TOPICS_PER_PAGE : page * TOPICS_PER_PAGE]
    ]

    here_btn = None
    if event.is_group:  # the topic the menu is shown in
        here = _norm(chats.thread_of(await event.get_message()))
        if here != current:
            here_btn = Button.inline(
                l10n["menu_btn_topic_here"] % _cut(await _topic_label(chat_id, here, lang)),
                data(here),
                style="success",
            )
    title = (sub.title or sub.feed.title or sub.feed.link) if sub else ""
    if mode == "sub":
        back = Button.inline(l10n["menu_btn_back"], f"set={sub_id}|1{tail}")
    else:
        back = ui.btn(l10n["menu_btn_back"], "h" if mode == "def" else "ma", tail=tail)
    keyboard = ui.grid(
        here_btn,
        *_pairs(buttons),
        _pager(page, pages, ui.cb("mt") if mode == "all" else ui.cb("tp", sub_id), lang=lang, tail=tail),
        ui.btn(l10n["menu_btn_new_topic"] % title[:30], "tn", sub_id, tail=tail, style="primary")
        if sub and chats.can_manage_topics(chat)
        else None,
        ui.btn(l10n["menu_btn_by_link"], "in", "tp", sub_id, tail=tail) if mode != "all" else None,
        back,
    )

    if mode == "all":
        return l10n["menu_topic_pick_all_html"] % {"n": await inner.utils.count_sub(chat_id)}, keyboard
    current_label = escape_html(await _topic_label(chat_id, current, lang))
    if mode == "sub":
        return l10n["menu_topic_pick_html"] % {"title": escape_html(title), "current": current_label}, keyboard
    return l10n["menu_topic_pick_default_html"] % {"current": current_label}, keyboard


@ui.op("tp")
async def op_topic_pick(event: TypeEventCb, args, page, *, lang, chat_id, tail):  # tp=<sub|0>|<page>
    sub_id = int(args[0])
    await ui.show(
        event,
        *await topic_picker(
            event,
            lang=lang,
            chat_id=chat_id,
            tail=tail,
            mode="sub" if sub_id else "def",
            sub_id=sub_id,
            page=page,
        ),
    )


@ui.op("ts")
async def op_topic_set(event: TypeEventCb, args, page, *, lang, chat_id, tail):  # ts=<sub|0>,<tid>[,p]|<page>
    l10n = i18n[lang]
    sub_id, tid = int(args[0]), int(args[1])
    sub = await _get_sub(sub_id, chat_id) if sub_id else None
    if sub_id and sub is None:
        await event.answer(l10n["subscription_not_exist"], alert=True)
        return
    state = await _topic_state(event, chat_id, tid, lang)
    if state is None:
        return
    value = tid if tid > 1 else None
    if sub is not None:
        await inner.customization.set_sub_topic(sub, value)
    else:
        await inner.utils.set_user_default_topic(chat_id, value)
    toast = (
        l10n["menu_toast_topic_closed"]
        if state == TOPIC_CLOSED
        else l10n["menu_toast_topic_set"] % await _topic_label(chat_id, value, lang)
    )
    if args[2:] == ["p"]:  # from the pull list: stay there
        await ui.show(event, *await pull_screen(chat_id, _norm(tid), page, lang=lang, tail=tail), toast=toast)
    elif sub is not None:
        await ui.show(event, *await customization.render_sub_card(sub, lang=lang, page=1, tail=tail), toast=toast)
    else:
        await menu_home.show_home(event, lang=lang, chat_id=chat_id, toast=toast)


@ui.op("tn")
async def op_topic_new(event: TypeEventCb, args, page, *, lang, chat_id, tail):  # tn=<sub>
    sub = await _get_sub(int(args[0]), chat_id)
    if sub is None:
        await event.answer(i18n[lang]["subscription_not_exist"], alert=True)
        return
    title = (sub.title or sub.feed.title or sub.feed.link)[:128]
    tid = await _create_topic(event, chat_id, title, lang)
    if tid is None:
        return
    await inner.customization.set_sub_topic(sub, tid)
    await ui.show(
        event,
        *await customization.render_sub_card(sub, lang=lang, page=1, tail=tail),
        toast=i18n[lang]["menu_toast_topic_created"] % title,
    )


@ui.op("tr")
async def op_topic_recreate(event: TypeEventCb, args, page, *, lang, chat_id, tail):  # tr=<tid>
    l10n = i18n[lang]
    tid = int(args[0])
    old = await chats.ChatTopic.get_or_none(chat_id=chat_id, topic_id=tid)
    if old is None or old.state != TOPIC_DELETED:
        await event.answer(l10n["action_invalid"], alert=True)
        return
    title = old.title or l10n["menu_topic_unknown"] % tid
    new = await _create_topic(event, chat_id, title, lang)
    if new is None:
        return
    # the old row stays deleted; the feeds and the default move to the new topic
    await db.Sub.filter(user_id=chat_id, message_thread_id=tid).update(message_thread_id=new)
    await db.User.filter(id=chat_id, default_message_thread_id=tid).update(default_message_thread_id=new)
    await ui.show(
        event, *await topics_screen(chat_id, lang=lang, tail=tail), toast=l10n["menu_toast_topic_created"] % title
    )


@ui.op("mt")
async def op_move_all(event: TypeEventCb, args, page, *, lang, chat_id, tail):  # mt[=<tid>]|<page>
    if not args:
        await ui.show(
            event,
            *await topic_picker(event, lang=lang, chat_id=chat_id, tail=tail, mode="all", sub_id=0, page=page),
        )
        return
    l10n = i18n[lang]
    tid = int(args[0])
    state = await _topic_state(event, chat_id, tid, lang)
    if state is None:
        return
    value = tid if tid > 1 else None
    n = await db.Sub.filter(user_id=chat_id).update(message_thread_id=value)
    toast = (
        l10n["menu_toast_topic_closed"]
        if state == TOPIC_CLOSED
        else l10n["menu_toast_moved"] % {"n": n, "topic": await _topic_label(chat_id, value, lang)}
    )
    await ui.show(event, *await menu_subs.mass_screen(chat_id, lang=lang, tail=tail), toast=toast)


async def topic_from_text(chat_id: int, text: str) -> tuple[Optional[int], Optional[str]]:
    """
    The topic of a forum a text points to: a link to the topic or its number.

    :return: (topic id, None for General; i18n key of the error or None)
    """
    ref = chats.parse_topic_ref(text)
    if ref is None:
        return None, "menu_err_topic_ref"
    where, tid = ref
    if isinstance(where, int) and -(10**12 + where) != chat_id:
        return None, "menu_err_topic_other_chat"
    if isinstance(where, str):
        chat = await chats.get_chat(chat_id)
        names = {u.username.lower() for u in getattr(chat, "usernames", None) or ()}
        names.add((getattr(chat, "username", None) or "").lower())
        if where.lower() not in names:
            return None, "menu_err_topic_other_chat"
    if tid <= 1:
        return None, None
    try:
        await chats.validate_topic(chat_id, tid)
    except chats.TopicInvalid:
        return None, "menu_err_topic_ref"
    return tid, None


@ui.input_field("tp", prompt="menu_in_topic", placeholder="menu_in_topic_ph", url_ok=True)
async def input_topic(
    event: TypeEventMsg, text: str, p: ui.Pending, *, lang, chat_id
) -> Optional[str]:  # arg: sub id, 0 for the topic of new feeds
    l10n = i18n[lang]
    tid, err = await topic_from_text(chat_id, text)
    if err:
        return escape_html(l10n[err])
    if p.arg:
        sub = await _get_sub(p.arg, chat_id)
        if sub is None:
            return escape_html(l10n["subscription_not_exist"])
        await inner.customization.set_sub_topic(sub, tid)
        card = await customization.render_sub_card(sub, lang=lang, page=p.page, tail=p.tail)
    else:
        await inner.utils.set_user_default_topic(chat_id, tid)
        card = await menu_home.home_screen(
            lang=lang,
            chat_id=chat_id,
            viewer_id=event.sender_id,
            in_chat_id=event.chat_id,
            thread=chats.thread_of(event.message) if event.is_group else None,
        )
    await ui.replace_card(event, p, *card, lang=lang)


# ---------------------------------------------------------------- S8t feeds by topic


async def topics_screen(chat_id: int, *, lang: Optional[str], tail: str) -> tuple[str, ui.Buttons]:
    """S8t: the topics of a forum with the number of feeds in each."""
    l10n = i18n[lang]
    counts = Counter(
        _norm(tid) for tid in await db.Sub.filter(user_id=chat_id).values_list("message_thread_id", flat=True)
    )
    rows = [ui.btn(f"{l10n['menu_topic_general']} · {counts[0]}", "l", 0, page=1, tail=tail)]
    # shortcut: no pager, a forum with more than MAX_TOPIC_ROWS known topics shows the first ones only
    rows += [
        ui.btn(f"{_cut(chats.topic_button_text(t), 40)} · {counts[t.topic_id]}", "l", t.topic_id, page=1, tail=tail)
        for t in (await chats.known_topics(chat_id))[:MAX_TOPIC_ROWS]
    ]
    return l10n["menu_topics_html"], ui.grid(*rows, ui.btn(l10n["menu_btn_back"], "h", tail=tail))


@ui.op("lt")
async def op_topics(event: TypeEventCb, args, page, *, lang, chat_id, tail):
    await ui.show(event, *await topics_screen(chat_id, lang=lang, tail=tail))


async def topic_list_screen(
    chat_id: int, topic_id: int, page: int, *, lang: Optional[str], tail: str
) -> tuple[str, ui.Buttons]:
    """The feeds of a topic (0: General) with the actions on the topic."""
    l10n = i18n[lang]
    tid = _norm(topic_id)
    where = {"message_thread_id": tid} if tid else {"message_thread_id__isnull": True}
    topic = await chats.ChatTopic.get_or_none(chat_id=chat_id, topic_id=tid) if tid else None
    user = await db.User.get_or_none(id=chat_id)
    default = _norm(user.default_message_thread_id if user else None)
    label = await chats.topic_label(chat_id, tid, lang) if tid else None
    text = l10n["menu_topic_list_html"] % {
        "topic": escape_html(label or (l10n["menu_topic_unknown"] % tid if tid else l10n["menu_topic_general"])),
        "n": await inner.utils.count_sub(chat_id, **where),
    }
    subs = await inner.utils.get_sub_choosing_buttons(
        chat_id, page, "set", ui.cb("l", tid), lang=lang, tail=tail, **where
    )
    return text, ui.grid(
        ui.btn(l10n["menu_btn_recreate"], "tr", tid, tail=tail)
        if topic is not None and topic.state == TOPIC_DELETED
        else None,
        ui.btn(l10n["menu_btn_pull"], "pm", tid, page=1, tail=tail),
        ui.btn(l10n["menu_btn_make_default"], "ts", 0, tid, tail=tail) if default != tid else None,
        ui.btn(l10n["menu_btn_back_topics"], "lt", tail=tail),
    ) + (subs or ())


@ui.op("l")
async def op_topic_list(event: TypeEventCb, args, page, *, lang, chat_id, tail):  # l=<tid|0>|<page>
    await ui.show(event, *await topic_list_screen(chat_id, int(args[0]), page, lang=lang, tail=tail))


async def pull_screen(
    chat_id: int, topic_id: int, page: int, *, lang: Optional[str], tail: str
) -> tuple[str, ui.Buttons]:
    """The feeds outside a topic (0: General); a tap moves one into it."""
    l10n = i18n[lang]
    tid = _norm(topic_id)
    outside = (
        Q(message_thread_id__isnull=True) | Q(message_thread_id__not=tid)
        if tid
        else Q(message_thread_id__isnull=False)
    )
    page, pages, subs, _ = await inner.utils.get_sub_list_by_page(chat_id, page, SUBS_PER_PULL_PAGE, True, outside)
    label = await chats.topic_label(chat_id, tid, lang) if tid else l10n["menu_topic_general"]
    text = l10n["menu_pull_html"] % escape_html(label or l10n["menu_topic_unknown"] % tid)
    if not subs:
        text += "\n\n" + escape_html(l10n["menu_pull_empty"])
    return text, ui.grid(
        *(
            Button.inline(
                ("⏸ " if s.state == 0 else "") + _cut(s.title or s.feed.title, 60),
                ui.cb("ts", s.id, tid, "p", page=page, tail=tail),
            )
            for s in subs
        ),
        _pager(page, pages, ui.cb("pm", tid), lang=lang, tail=tail),
        ui.btn(l10n["menu_btn_back"], "l", tid, page=1, tail=tail),
    )


@ui.op("pm")
async def op_pull(event: TypeEventCb, args, page, *, lang, chat_id, tail):  # pm=<tid|0>|<page>
    await ui.show(event, *await pull_screen(chat_id, int(args[0]), page, lang=lang, tail=tail))


@ui.op("dt")
async def op_default_here(event: TypeEventCb, args, page, *, lang, chat_id, tail):  # S14: new feeds go here
    if not event.is_group:
        await event.answer(i18n[lang]["action_invalid"], alert=True)
        return
    tid = _norm(chats.thread_of(await event.get_message()))
    if tid:
        await chats.fetch_topics(chat_id, (tid,))  # learn its title
    await inner.utils.set_user_default_topic(chat_id, tid or None)
    await menu_home.show_home(
        event,
        lang=lang,
        chat_id=chat_id,
        toast=i18n[lang]["menu_toast_topic_set"] % await _topic_label(chat_id, tid, lang),
    )


@ui.op("rf")
async def op_refresh(event: TypeEventCb, args, page, *, lang, chat_id, tail):  # recheck the rights and topics
    if chat_id < 0:
        chats.forget_chat(chat_id)
        forget_self_admin(chat_id)
        # the gatekeeper has just checked that the bot is in the chat: None is a failed request, not news
        if (chat := await chats.get_chat(chat_id)) is not None:
            status = STATUS_OK if chats.can_post(chat) else STATUS_NO_RIGHTS
            await chats.set_status(chat_id, status)
            if status == STATUS_OK:
                _notified.pop(("lost", chat_id), None)
            if chat.forum:
                cached = await chats.ChatTopic.filter(chat_id=chat_id).values_list("topic_id", flat=True)
                used = await db.Sub.filter(user_id=chat_id, message_thread_id__gt=1).values_list(
                    "message_thread_id", flat=True
                )
                await chats.fetch_topics(chat_id, [*cached, *used])
    await menu_home.show_home(event, lang=lang, chat_id=chat_id, toast=i18n[lang]["menu_toast_refreshed"])


@command_gatekeeper(only_manager=False)
async def cmd_topic_link(
    event: TypeEventMsg,
    *_,
    lang: Optional[str] = None,
    chat_id: Optional[int] = None,
    **__,
):  # command = /start t<bare>_<tid>: the feeds of a topic (S14 "settings in DM")
    chat_id = chat_id or event.chat_id
    tid = int(event.pattern_match["tid"])
    tid = tid if tid <= chats.INT32_MAX else 0
    await ui.show(
        event,
        *await topic_list_screen(chat_id, tid, 1, lang=lang, tail=get_callback_tail(event, chat_id)),
    )


# ---------------------------------------------------------------- S12 disconnect


@ui.op("dc")
async def op_disconnect_ask(event: TypeEventCb, args, page, *, lang, chat_id, tail):
    l10n = i18n[lang]
    if chat_id > 0:
        await event.answer(l10n["action_invalid"], alert=True)
        return
    title, _ = await _chat_info(chat_id)
    await ui.show(
        event,
        l10n["menu_disconnect_confirm_html"]
        % {"title": escape_html(title), "n": await inner.utils.count_sub(chat_id)},
        ui.grid(
            (
                ui.btn(l10n["menu_btn_disconnect_yes"], "dy", tail=tail, style="danger"),
                ui.btn(l10n["menu_btn_no"], "h", tail=tail),
            )
        ),
    )


@ui.op("dy")
async def op_disconnect(event: TypeEventCb, args, page, *, lang, chat_id, tail):
    l10n = i18n[lang]
    if chat_id > 0:
        await event.answer(l10n["action_invalid"], alert=True)
        return
    title, _ = await _chat_info(chat_id)  # before the registry rows are gone
    if backup := await inner.sub.export_opml(chat_id):
        await respond_to_event(
            event,
            "",
            file=backup,
            attributes=(types.DocumentAttributeFilename("RSStT_unsub_all_backup.opml"),),
        )
    await inner.sub.unsub_all(chat_id, lang=lang)
    await chats.unlink_chat(chat_id)
    # a new message below the backup ("the backup is above")
    with suppress(RPCError):
        await event.delete()
    await ui.show(
        event,
        escape_html(l10n["menu_disconnect_done"] % title),
        ui.grid(
            (
                ui.btn(l10n["menu_btn_leave"], "lv", tail=tail, style="danger"),
                ui.btn(l10n["menu_btn_stay"], "c"),
            )
        ),
        edit=False,
    )


@ui.op("lv")
async def op_leave(event: TypeEventCb, args, page, *, lang, chat_id, tail):
    l10n = i18n[lang]
    if chat_id > 0 or not await leave_chat(chat_id):
        await event.answer(l10n["action_invalid"], alert=True)
        return
    await ui.show(event, *await chats_screen(event.sender_id, 1, lang=lang), toast=l10n["menu_toast_left"])


# ---------------------------------------------------------------- S18 notifications


async def _lang_of(user_id: int) -> Optional[str]:
    lang = await db.User.get_or_none(id=user_id).values_list("lang", flat=True)
    return lang if lang != "null" else None


def _once(key: tuple) -> bool:
    """Whether a notification is news: each one is sent at most once a day."""
    if key in _notified:
        return False
    _notified[key] = True
    return True


async def _notify(
    recipients: Iterable[int], render: Callable[[Optional[str]], Awaitable[tuple[str, Optional[ui.Buttons]]]]
) -> None:
    """Send a note to each recipient in their language; delivery failures are only logged."""
    for user_id in recipients:
        text, buttons = await render(await _lang_of(user_id))
        try:
            await env.bot.send_message(user_id, text, buttons=buttons or None, parse_mode="html", link_preview=False)
        except (UserIsBlockedError, PeerIdInvalidError, InputUserDeactivatedError):
            pass
        except (RPCError, ValueError) as e:  # ValueError: the user never met the bot
            logger.warning(f"Failed to send a chat notification to {user_id}: {e!r}")


def _resume_btn(chat_id: int, paused: int, lang: Optional[str]):
    if not paused:
        return None
    return Button.inline(
        i18n[lang]["menu_btn_resume_n"] % paused, f"activate_all_subs{tail_for(chat_id)}", style="success"
    )


async def notify_chat_lost(chat_id: int, status: int = STATUS_LOST) -> None:
    """S18-lost: the bot was removed from the chat or cannot post there anymore; at most once a day per chat."""
    if not _once(("lost", chat_id)):
        return
    logger.info(f"Telling the admins of {chat_id} that the chat is lost (status {status})")
    title, kind = await _chat_info(chat_id)
    paused = await inner.utils.count_sub(chat_id, state=0)
    link = ui.bot_link(kind="startchannel" if kind == KIND_CHANNEL else "startgroup")

    async def render(lang):
        l10n = i18n[lang]
        return l10n["menu_note_lost_html"] % {"title": escape_html(title), "n": paused}, ui.grid(
            (
                Button.url(l10n["menu_btn_readd"], link),
                ui.btn(l10n["menu_btn_check"], "rf", tail=tail_for(chat_id)),
            ),
            ui.btn(l10n["menu_btn_forget"], "rm", _bare(chat_id), style="danger"),
        )

    await _notify(await chats.link_recipients(chat_id), render)


async def notify_chat_added(chat_id: int, actor_id: int) -> None:
    """S18-added: tell the admin who added the bot to a chat what to do next."""
    if not _once(("added", chat_id)):
        return
    title, _ = await _chat_info(chat_id)
    paused = await inner.utils.count_sub(chat_id, state=0)
    tail = tail_for(chat_id)

    async def render(lang):
        l10n = i18n[lang]
        return l10n["menu_note_added_html"] % escape_html(title), ui.grid(
            (
                ui.btn(l10n["menu_btn_add_there"], "a", tail=tail, style="primary"),
                ui.btn(l10n["menu_btn_open"], "h", tail=tail),
            ),
            _resume_btn(chat_id, paused, lang),
        )

    await _notify((actor_id,), render)


async def notify_rights_back(chat_id: int) -> None:
    """S18-rights back: the bot may post in the chat again (its feeds stay paused until resumed)."""
    if not _once(("back", chat_id)):
        return
    title, _ = await _chat_info(chat_id)
    paused = await inner.utils.count_sub(chat_id, state=0)

    async def render(lang):
        return i18n[lang]["menu_note_rights_back_html"] % escape_html(title), ui.grid(
            _resume_btn(chat_id, paused, lang)
        )

    await _notify(await chats.link_recipients(chat_id), render)


async def notify_topic_problem(chat_id: int, sub_id: int, topic_id: int, reason: str) -> None:
    """
    S18-topic, called by the notifier: the topic of a sub is closed or deleted, its posts go to General.

    :param reason: 'closed' or 'deleted'
    """
    if chat_id > 0:
        return  # no topics in a DM
    deleted = reason == "deleted"
    await chats.remember_topic(chat_id, topic_id, state=TOPIC_DELETED if deleted else TOPIC_CLOSED)
    if not _once(("topic", chat_id, sub_id)):
        return
    sub = await db.Sub.get_or_none(id=sub_id, user_id=chat_id).prefetch_related("feed")
    if sub is None:
        return
    topic = await chats.ChatTopic.get_or_none(chat_id=chat_id, topic_id=topic_id)
    title, _ = await _chat_info(chat_id)
    tail = tail_for(chat_id)

    async def render(lang):
        l10n = i18n[lang]
        return l10n["menu_note_topic_html"] % {
            "topic": escape_html(topic.title if topic and topic.title else l10n["menu_topic_unknown"] % topic_id),
            "chat": escape_html(title),
            "feed": escape_html(sub.title or sub.feed.title),
        }, ui.grid(
            (
                ui.btn(l10n["menu_btn_other_topic"], "tp", sub_id, page=1, tail=tail, style="primary"),
                ui.btn(l10n["menu_btn_recreate"], "tr", topic_id, tail=tail) if deleted else None,
            )
        )

    await _notify(await chats.link_recipients(chat_id), render)


# ---------------------------------------------------------------- system handlers (no gatekeeper)


def _present(p) -> bool:
    # a restricted (not kicked) bot is still a member
    return isinstance(p, _PRESENT) or (
        isinstance(p, types.ChannelParticipantBanned) and not p.left and not p.banned_rights.view_messages
    )


def _can_post(chat: types.Channel, p) -> bool:
    """From the participant of the update: the chat entity may lag behind it."""
    if isinstance(p, types.ChannelParticipantBanned):
        return False  # restricted
    if not chat.broadcast:
        return True
    return isinstance(p, types.ChannelParticipantCreator) or (
        isinstance(p, types.ChannelParticipantAdmin) and bool(p.admin_rights.post_messages)
    )


async def _actor_allowed(user_id: int) -> bool:
    """Whether the user who added the bot may use it (the gatekeeper rule)."""
    if user_id in env.MANAGER:
        return True
    state = await db.User.get_or_none(id=user_id).values_list("state", flat=True) or 0
    return state >= 1 or (bool(db.EffectiveOptions.multiuser) and state >= 0)


async def _notify_added_later(chat_id: int, actor_id: int) -> None:
    try:
        await asyncio.sleep(ADDED_NOTE_DELAY)
        if chat_id not in _just_linked:
            await notify_chat_added(chat_id, actor_id)
    except Exception as e:
        logger.warning(f"Failed to tell {actor_id} that the bot was added to {chat_id}", exc_info=e)


async def _on_bot_membership(update: types.UpdateChannelParticipant) -> None:
    chat_id = get_peer_id(types.PeerChannel(update.channel_id))
    was, now = _present(update.prev_participant), _present(update.new_participant)
    chats.forget_chat(chat_id)
    forget_self_admin(chat_id)
    chat = await chats.get_chat(chat_id) if now else None
    if now and chat is None:
        logger.warning(f"Cannot fetch {chat_id} after a membership change of the bot, status left as it was")
        return
    if now and _can_post(chat, update.new_participant):
        status = STATUS_OK
    else:
        status = STATUS_NO_RIGHTS if now else STATUS_LOST
    prev = await chats.set_status(chat_id, status)
    if status != STATUS_OK:
        _notified.pop(("back", chat_id), None)
        _notified.pop(("added", chat_id), None)  # added back within a day: news again, with the resume button
        if prev == STATUS_OK and await inner.utils.have_subs(chat_id):
            await inner.utils.activate_or_deactivate_all_subs(chat_id, activate=False)
            await notify_chat_lost(chat_id, status)
        return
    _notified.pop(("lost", chat_id), None)  # a later loss is news again
    actor = update.actor_id
    if (
        not was
        and actor
        and actor != env.bot_id
        and await _actor_allowed(actor)
        and (await is_user_admin(chat_id, actor))[0]
    ):  # added by an admin who may use the bot: connect the chat for them
        await chats.link_chat(actor, chat_id, chat.title, chats.kind_of(chat), STATUS_OK)
        env.loop.create_task(_notify_added_later(chat_id, actor))
    elif prev != STATUS_OK:
        await notify_rights_back(chat_id)


async def on_bot_membership(update: types.UpdateChannelParticipant) -> None:
    """The bot was added to, removed from, promoted or demoted in a channel or group. Never stops propagation."""
    try:
        await _on_bot_membership(update)
    except Exception as e:
        logger.error(f"Failed to handle a membership change of the bot in {update.channel_id}", exc_info=e)


async def on_topic_action(event: TypeEventChatAction) -> None:
    """A forum topic was created or edited: keep the topic cache of known chats up to date."""
    try:
        if not await chats.chat_known(event.chat_id):
            return
        msg = event.action_message
        action = msg.action
        if isinstance(action, types.MessageActionTopicCreate):
            await chats.remember_topic(event.chat_id, msg.id, action.title, TOPIC_OPEN)
            return
        closed = action.closed  # None: not changed by this edit
        state = TOPIC_CLOSED if closed else TOPIC_OPEN if closed is False else None
        await chats.remember_topic(event.chat_id, chats.thread_of(msg), action.title, state)
    except Exception as e:
        logger.error(f"Failed to handle a topic event in {event.chat_id}", exc_info=e)
