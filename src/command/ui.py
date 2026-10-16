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
Core of the button menu: callback data codec, the ``m:`` and ``ad:`` routers with their op registries,
``show()`` and text input through ForceReply prompts.

Callback data: ``m:<op>[=<a>[,<b>[,<c>]]][|<page>][%<target>]`` (menu) and ``ad:<op>[=<args>][|<page>]`` (admin,
DM of a manager only). Menu modules register ops with ``@op('h')`` / ``@op('h', admin=True)`` and input fields
with ``@input_field('t', prompt=...)`` when imported.
"""

from __future__ import annotations

import re
import struct
from collections.abc import Awaitable, Callable
from contextlib import suppress
from functools import partial
from typing import NamedTuple, Optional, TypeVar

from cachetools import LRUCache, TTLCache
from telethon import Button, events
from telethon.errors import BadRequestError, MessageNotModifiedError, QueryIdInvalidError, RPCError
from telethon.tl import types
from telethon.tl.functions.channels import GetParticipantRequest

from .. import env
from ..i18n import i18n
from . import inner
from .types import *
from .utils import (
    command_gatekeeper,
    escape_html,
    get_callback_tail,
    logger,
    respond_to_event,
)

MENU_RE = (
    r"^m:(?P<op>[a-z]{1,3})(?:=(?P<args>[\w,-]{1,40}))?(?:\|(?P<page>\d{1,3}))?"
    r"(%(?P<target>\+?\d+))?$"
)
ADMIN_RE = (
    r"^ad:(?P<op>[a-z]{1,2})(?:=(?P<args>[\w,-]{1,40}))?(?:\|(?P<page>\d{1,3}))?$"
)
TAIL_RE = re.compile(r"%(?P<target>\+?\d+)")
# a lone link or domain (habr.com, кц.рф, host:port/path); not an IP address, not two links, not a command
PREVIEW_RE = r"(?i)^\s*(?P<url>(?:https?://)?(?:[\w-]+\.)+[^\W\d_]{2,}(?::\d+)?(?:[/?#]\S*)?)\s*$"
_PREVIEW = re.compile(PREVIEW_RE)

Buttons = tuple[tuple[types.KeyboardInlineButton, ...], ...]
F = TypeVar("F", bound=Callable)

# op signature: async (event, args: list[str], page: int, *, lang, chat_id: int, tail: str) -> None
OPS: dict[str, Callable[..., Awaitable[None]]] = {}
ADMIN_OPS: dict[str, Callable[..., Awaitable[None]]] = {}

# admin rights asked for in "add the bot" links, the same as in the RequestPeer buttons
_LINK_ADMIN_RIGHTS = {
    "startchannel": "post_messages+edit_messages+delete_messages",
    "startgroup": "manage_topics+delete_messages",
}

disabled = inner.utils.disabled_button
copy_btn = inner.utils.copy_button


def op(name: str, *, admin: bool = False) -> Callable[[F], F]:
    """Register a menu op (``m:<name>``) or an admin op (``ad:<name>``)."""
    registry = ADMIN_OPS if admin else OPS
    assert re.fullmatch(r"[a-z]{1,2}" if admin else r"[a-z]{1,3}", name), name
    assert name not in registry, f"duplicate op {name}"

    def register(func: F) -> F:
        registry[name] = func
        return func

    return register


def cb(
    op: str, *args, page: Optional[int] = None, tail: str = "", admin: bool = False
) -> str:
    """Callback data of an op; admin data never carries a tail."""
    data = f"{'ad' if admin else 'm'}:{op}"
    if args:
        data += "=" + ",".join(map(str, args))
    if page is not None:
        data += f"|{page}"
    return data if admin else data + tail


def btn(
    text: str,
    op: str,
    *args,
    page: Optional[int] = None,
    tail: str = "",
    style: Optional[str] = None,
) -> types.KeyboardInlineButton:
    return Button.inline(text, cb(op, *args, page=page, tail=tail), style=style)


def abtn(
    text: str,
    op: str,
    *args,
    page: Optional[int] = None,
    style: Optional[str] = None,
) -> types.KeyboardInlineButton:
    return Button.inline(text, cb(op, *args, page=page, admin=True), style=style)


def grid(*rows) -> Buttons:
    """Rows of buttons (a lone button is a row of one); None buttons and empty rows are dropped."""
    result = []
    for row in rows:
        row = tuple(
            b
            for b in (row if isinstance(row, (list, tuple)) else (row,))
            if b is not None
        )
        if row:
            result.append(row)
    return tuple(result)


def bot_link(payload: str = "", *, kind: str = "start") -> str:
    """
    Deep link to the bot.

    :param payload: start parameter ('g<bare>', 't<bare>_<tid>'); ignored by 'startchannel'
    :param kind: 'start' | 'startchannel' | 'startgroup' (the last two ask for the admin rights the menu needs)
    """
    base = f"https://t.me/{env.bot_peer.username}"
    if kind == "start":
        return f"{base}?start={payload}" if payload else base
    rights = _LINK_ADMIN_RIGHTS[kind]
    if kind == "startchannel":
        return f"{base}?startchannel&admin={rights}"
    return f"{base}?startgroup={payload or 1}&admin={rights}"


def card_url(msg) -> Optional[str]:
    """The URL a card carries: its first text link (the feed URL of a preview card)."""
    return next(
        (
            e.url
            for e in getattr(msg, "entities", None) or ()
            if isinstance(e, types.MessageEntityTextUrl)
        ),
        None,
    )


async def show(
    event: TypeEventCollectionMsgOrCb,
    text: str,
    buttons=None,
    *,
    toast: Optional[str] = None,
    edit: Optional[bool] = None,
) -> None:
    """
    Show a screen: edit the menu message for a callback (``edit=None``), else send a new message.

    :param toast: shown first, for callbacks only: edit() answers the query itself and the answer cannot change
    """
    is_callback = isinstance(event, TypeEventCb)
    if toast and is_callback:
        with suppress(QueryIdInvalidError):  # answered too late (a slow op): show the screen anyway
            await event.answer(toast)
    with suppress(MessageNotModifiedError):  # the same screen again, e.g. a double tap
        if is_callback if edit is None else edit:
            await event.edit(
                text, buttons=buttons, parse_mode="html", link_preview=False
            )
        else:
            await respond_to_event(
                event, text, buttons=buttons, parse_mode="html", link_preview=False
            )


async def _route(
    event: TypeEventCb,
    registry: dict,
    *,
    lang: Optional[str],
    chat_id: int,
    admin: bool,
) -> None:
    m = event.pattern_match  # telethon matches callback data as bytes
    handler = registry.get(m.group("op").decode())
    if handler is None or (not event.is_private and not await _on_keyboard(event)):
        await event.answer(i18n[lang]["action_invalid"], alert=True)
        return
    args = m.group("args").decode().split(",") if m.group("args") else []
    page = int(m.group("page")) if m.group("page") else 1
    try:
        tail = "" if admin else get_callback_tail(event, chat_id)
        await handler(event, args, page, lang=lang, chat_id=chat_id, tail=tail)
    # malformed args from a forged or outdated button; ids beyond int32/int64 fail when serialized for Telegram
    except (ValueError, IndexError, OverflowError, struct.error) as e:
        logger.warning(f"Bad menu callback {event.data!r}", exc_info=e)
        await event.answer(i18n[lang]["action_invalid"], alert=True)


async def _on_keyboard(event: TypeEventCb) -> bool:
    """Whether the data is the one of a button of the message: in a chat any admin may forge any data."""
    markup = getattr(await event.get_message(), "reply_markup", None)
    return isinstance(markup, types.ReplyInlineMarkup) and any(
        isinstance(t := getattr(b, "type", None), types.InlineButtonTypeCallback) and t.data == event.data
        for row in markup.rows
        for b in row.buttons
    )


@command_gatekeeper(only_manager=False)
async def callback_menu(
    event: TypeEventCb,
    *_,
    lang: Optional[str] = None,
    chat_id: Optional[int] = None,
    **__,
):  # callback data = m:<op>[=<args>][|<page>][%<target>]
    await _route(event, OPS, lang=lang, chat_id=chat_id, admin=False)


@command_gatekeeper(only_manager=True)
async def callback_admin(
    event: TypeEventCb,
    *_,
    lang: Optional[str] = None,
    chat_id: Optional[int] = None,
    **__,
):  # callback data = ad:<op>[=<args>][|<page>]
    await _route(event, ADMIN_OPS, lang=lang, chat_id=chat_id, admin=True)


# ---------------------------------------------------------------- text input (ForceReply)


class Field(NamedTuple):
    # (event, text, p, *, lang, chat_id) -> error text or None
    handler: Callable[..., Awaitable[Optional[str]]]
    prompt: str  # i18n key
    placeholder: str  # i18n key or ''
    admin: bool  # manager-only field (ad:in)
    url_ok: bool  # a bare DM message that looks like a URL may answer it
    files: bool  # accepts a document (opml)


class Pending(NamedTuple):
    field: str
    sender_id: Optional[int]
    arg: int
    tail: str  # '' or '%<bare>' of the remote target
    card_msg_id: Optional[int]
    page: int


FIELDS: dict[str, Field] = {}
# (chat_id, prompt_msg_id) -> Pending
PENDING: TTLCache = TTLCache(maxsize=4096, ttl=600)
# sender_id -> (chat_id, prompt_msg_id): a bare DM message may answer the last prompt
PENDING_DM: TTLCache = TTLCache(maxsize=4096, ttl=600)

# (chat_id, prompt_msg_id) of every prompt this process sent: in a group only these can be stale
ASKED: LRUCache = LRUCache(maxsize=4096)

_URL_PREFIXES = ("http://", "https://")


def input_field(
    code: str,
    *,
    prompt: str,
    placeholder: str = "",
    admin: bool = False,
    url_ok: bool = False,
    files: bool = False,
):
    """
    Register a text input field (``m:in=<code>,<arg>`` / ``ad:in=<code>,<arg>``).

    The handler is ``async (event, text, p: Pending, *, lang, chat_id) -> Optional[str]``: an error text keeps the
    prompt open and is sent as a reply, None closes it (prompt and answer are deleted).
    """
    assert re.fullmatch(r"[a-z]{1,4}", code), code
    assert code not in FIELDS, f"duplicate input field {code}"

    def register(handler):
        FIELDS[code] = Field(handler, prompt, placeholder, admin, url_ok, files)
        return handler

    return register


async def ask_input(
    event: TypeEventCollectionMsgOrCb,
    field: str,
    arg: int = 0,
    *,
    lang: Optional[str],
    chat_id: int,
    tail: str = "",
    page: int = 1,
    text: Optional[str] = None,
) -> None:
    """Send a ForceReply prompt for a field and wait (10 min) for the answer of the same user."""
    f = FIELDS[field]
    l10n = i18n[lang]
    is_callback = isinstance(event, TypeEventCb)
    card = await event.get_message() if is_callback else None
    reply_to = inner.chats.thread_of(card if is_callback else event.message)
    if text is None:
        text = l10n[f.prompt]
        if not f.prompt.endswith("_html"):
            text = escape_html(text)
    if event.is_group:
        if is_callback and await _is_anonymous(event):
            # the mention below would reveal them, and their answer would come from the group anyway
            await event.answer(l10n["menu_input_anonymous"], alert=True)
            return
        # selective ForceReply shows up for the mentioned user only
        sender = await event.get_sender()
        name = escape_html(getattr(sender, "first_name", None) or event.sender_id)
        text = (
            f'<a href="tg://user?id={event.sender_id}">{name}</a>, {text}'
            f"\n<i>{escape_html(l10n['menu_input_group_hint'])}</i>"
        )
    placeholder = l10n[f.placeholder][:64] if f.placeholder else None
    prompt = await env.bot.send_message(
        event.chat_id,
        text,
        parse_mode="html",
        reply_to=reply_to,
        buttons=Button.force_reply(
            single_use=True, selective=True, placeholder=placeholder or None
        ),
    )
    key = (event.chat_id, prompt.id)
    PENDING[key] = Pending(
        field, event.sender_id, arg, tail, card.id if card else None, page
    )
    ASKED[key] = True
    if event.is_private:
        PENDING_DM[event.sender_id] = key
    if is_callback:
        await event.answer()


async def _is_anonymous(event: TypeEventCb) -> bool:
    """Whether the user who pressed is an anonymous admin of the group."""
    try:
        result = await env.bot(
            GetParticipantRequest(
                await env.bot.get_input_entity(event.chat_id),
                await env.bot.get_input_entity(event.sender_id),
            )
        )
    except (RPCError, ValueError):  # the gatekeeper has just checked the admin: rather ask than fail
        return False
    rights = getattr(result.participant, "admin_rights", None)
    return bool(rights and rights.anonymous)


async def replace_card(
    event: TypeEventMsg, p: Pending, text: str, buttons, *, lang: Optional[str]
) -> None:
    """Show the result of an input in the card the prompt came from (marked as saved), or in a new message."""
    text = f"{i18n[lang]['menu_saved']}\n\n{text}"
    if p.card_msg_id:
        try:
            await env.bot.edit_message(
                event.chat_id,
                p.card_msg_id,
                text,
                buttons=buttons,
                parse_mode="html",
                link_preview=False,
            )
            return
        except MessageNotModifiedError:
            return
        except (
            BadRequestError
        ):  # MessageIdInvalidError and alike: the card is gone or too old to edit
            pass
    await respond_to_event(
        event, text, buttons=buttons, parse_mode="html", link_preview=False
    )


def _pending_match(e) -> bool:
    """Whether a new message answers a pending prompt; sets e.pending_key and e.pattern_match (the tail)."""
    text = e.raw_text or ""
    if text.startswith("/"):
        return False
    if getattr(e.message.reply_to, "reply_to_peer_id", None):
        return False  # a reply to a message of another chat, whose id may be the one of a prompt
    key = (e.chat_id, e.reply_to_msg_id) if e.is_reply else None
    p = PENDING.get(key)
    if p is None:
        # in a forum a message without a reply points to the topic root, never a prompt: no match
        if not e.is_private or e.is_reply:
            return False
        key = PENDING_DM.get(e.sender_id)
        p = PENDING.get(key)
        if p is None:
            return False
        head = text.lstrip().lower()
        if head.startswith("✖️") or (
            (head.startswith(_URL_PREFIXES) or _PREVIEW.match(text)) and not FIELDS[p.field].url_ok
        ):  # a cancel key of a reply keyboard, or a link or domain meant for a preview
            return False
    f = FIELDS[p.field]
    if p.sender_id != e.sender_id:
        return False
    if e.message.document is not None and not f.files:
        return False
    if e.message.document is None and not text.strip():
        return False
    e.pending_key = key
    # the gatekeeper does the full remote check on the target in the tail
    e.pattern_match = TAIL_RE.match(p.tail) if p.tail else None
    return True


class PendingReply(events.NewMessage):
    """An answer to a pending prompt of ``ask_input``. Must be registered first among message handlers."""

    def __init__(self):
        super().__init__(func=_pending_match)


async def _stale_match(e) -> bool:
    """A reply to a ForceReply prompt of the bot that is not pending anymore (expired or lost on restart)."""
    text = e.raw_text or ""
    if not e.is_reply or text.startswith("/"):
        return False
    if not e.is_private and text.lstrip().lower().startswith(_URL_PREFIXES):
        return False  # in a group a link goes to ReplyMessage: it subscribes that very group
    r = e.message.reply_to
    if (
        not isinstance(r, types.MessageReplyHeader)
        or r.reply_to_peer_id
        or (r.forum_topic and not r.reply_to_top_id)
    ):
        return False  # a story, a message of another chat, or just a message in a topic: skip the fetch
    key = (e.chat_id, r.reply_to_msg_id)
    if key in PENDING:
        return False
    if key in ASKED:
        return True
    if not e.is_private:
        # the prompts of the old /sub and /import never expire (ReplyMessage and NewFileMessage answer them),
        # shortcut: a menu prompt of a group sent before a restart gets no ⌛, since fetching every reply in a
        # busy group costs too much; persist ASKED if that matters
        return False
    # in a DM only the menu sends ForceReply prompts; an error raised in a filter makes telethon drop the update
    try:
        reply = await e.get_reply_message()
    except (RPCError, ValueError):
        return False
    return (
        reply is not None
        and reply.sender_id == env.bot_id
        and isinstance(reply.reply_markup, types.ReplyKeyboardForceReply)
    )


class StalePrompt(events.NewMessage):
    """A reply to an outdated prompt; registered right after ``PendingReply``."""

    def __init__(self):
        super().__init__(func=_stale_match)


async def on_pending_input(event: TypeEventMsg):
    """The handler of ``PendingReply``."""
    # unbind bare DM messages before the gatekeeper: once it refuses (e.g. no admin of the tail chat anymore),
    # the next DM texts must not hit this prompt again; a retry of the field binds them back
    event.pending_in_dm = PENDING_DM.get(event.sender_id) == event.pending_key
    if event.pending_in_dm:
        del PENDING_DM[event.sender_id]
    await _answer_pending(event)


@command_gatekeeper(only_manager=False, timeout=300)
async def _answer_pending(
    event: TypeEventMsg,
    *_,
    lang: Optional[str] = None,
    chat_id: Optional[int] = None,
    **__,
):
    key = event.pending_key
    p = PENDING.pop(key, None)
    if p is None:
        return  # answered meanwhile
    f = FIELDS[p.field]
    if f.admin and event.sender_id not in env.MANAGER:
        return
    # chat_id is checked by the gatekeeper: the target of the tail, the group or the DM
    err = await f.handler(
        event, (event.raw_text or "").strip(), p, lang=lang, chat_id=chat_id
    )
    if err:
        PENDING[key] = p  # let the user try again
        if event.pending_in_dm:
            PENDING_DM[event.sender_id] = key
        await event.reply(err, parse_mode="html")
        return
    with suppress(RPCError):
        await env.bot.delete_messages(event.chat_id, key[1])
    with suppress(RPCError):
        await event.delete()


@command_gatekeeper(only_manager=False)
async def on_stale_reply(
    event: TypeEventMsg,
    *_,
    lang: Optional[str] = None,
    **__,
):
    await event.reply(i18n[lang]["menu_input_stale"])


@command_gatekeeper(only_manager=False)
async def on_reply_cancel(
    event: TypeEventMsg,
    *_,
    lang: Optional[str] = None,
    **__,
):  # the cancel key of a reply keyboard (RequestPeer)
    # cancel means cancel: no bare message answers a prompt after it
    PENDING_DM.pop(event.sender_id, None)
    await event.respond(i18n[lang]["menu_canceled"], buttons=Button.clear())


@op("x")
async def op_close(event: TypeEventCb, args, page, *, lang, chat_id, tail):
    try:
        await event.delete()
    except RPCError:  # e.g. too old to delete in a group: drop the buttons at least
        with suppress(RPCError):
            await event.edit(buttons=None)


async def _op_input(
    event: TypeEventCb, args, page, *, lang, chat_id, tail, admin: bool
):  # in=<field>[,<arg>]
    f = FIELDS.get(args[0])
    if f is None or f.admin != admin:
        await event.answer(i18n[lang]["action_invalid"], alert=True)
        return
    await ask_input(
        event,
        args[0],
        int(args[1]) if len(args) > 1 else 0,
        lang=lang,
        chat_id=chat_id,
        tail=tail,
        page=page,
    )


op("in")(partial(_op_input, admin=False))
op("in", admin=True)(partial(_op_input, admin=True))
