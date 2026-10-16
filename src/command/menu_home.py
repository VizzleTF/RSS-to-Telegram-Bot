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
Home of the button menu: onboarding, the home screens, the feed preview and subscribing from it.

Screens: S0/S1 home of the own DM, S1c home of a connected chat (DM, ``%T``), S14 card in a group, S2 new feed,
S3/S3e preview of a feed and its errors, S4 done, S13 language, S19 not understood.
"""

from __future__ import annotations

import asyncio
import calendar
import html
import re
from collections.abc import Sequence
from contextlib import suppress
from datetime import datetime, timezone
from typing import Optional
from urllib.parse import urlparse

from telethon import Button
from telethon.errors import FloodError, QueryIdInvalidError, RPCError
from telethon.utils import resolve_id

from .. import db, env, web
from ..errors_collection import UserBlockedErrors
from ..i18n import i18n
from ..parsing.post import get_post_from_entry
from ..parsing.utils import ensure_plain
from . import inner, ui
from .opml import opml_import
from .sub import cmd_sub
from .types import *
from .utils import (
    command_gatekeeper,
    escape_html,
    is_topic_error,
    logger,
    parse_command,
    respond_or_answer,
    respond_to_event,
    tail_for,
)

PREVIEW_RE = ui.PREVIEW_RE  # a lone link or domain
_PREVIEW = ui._PREVIEW
_SCHEME = re.compile(r"https?://", re.IGNORECASE)
_TELEGRAM = re.compile(
    r"(?:https?://)?(?:www\.)?(?:t\.me|telegram\.me|telegram\.dog)/(?:s/)?(?P<name>[a-z]\w{3,31})(?:[/?#]\S*)?",
    re.IGNORECASE | re.ASCII,
)

CHANNEL_REPLY_TTL = 60  # seconds before /menu and its answer are deleted from a channel
_DAY = 86400


def normalize_url(text: str) -> str:
    """Add https:// to a bare domain (habr.com)."""
    text = text.strip()
    return text if _SCHEME.match(text) else f"https://{text}"


def telegram_channel_name(url: str) -> Optional[str]:
    """The channel of a t.me / telegram.me / telegram.dog link, None if the URL is not one."""
    m = _TELEGRAM.fullmatch(url.strip())
    return m["name"] if m else None


def feed_stats(
    entries: Sequence[dict], now: datetime
) -> tuple[Optional[float], Optional[int]]:
    """
    :return: (posts a day over the last 7 days, minutes since the newest post), (None, None) if no entry is dated
    """
    times = [
        calendar.timegm(t)
        for t in (e.get("published_parsed") or e.get("updated_parsed") for e in entries)
        if t
    ]
    if not times:
        return None, None
    now_ts = now.timestamp()
    recent = sum(now_ts - t <= 7 * _DAY for t in times)
    # a feed keeps only its last entries: when they all are from the last days, count over those days only
    span = min(7 * _DAY, max(_DAY, now_ts - min(times)))
    return recent * _DAY / span, max(0, int(now_ts - max(times)) // 60)


def explain_feed_error(
    wf: web.WebFeed, lang: Optional[str], is_manager: bool
) -> tuple[str, str]:
    """
    Human words for a failed fetch (S3e).

    :return: (reason as plain text, hint as HTML)
    """
    l10n = i18n[lang]
    if name := telegram_channel_name(wf.ori_url or wf.url):
        return l10n["menu_err_telegram"], l10n["menu_hint_telegram_html"] % escape_html(
            name
        )
    error_name = wf.error.error_name if wf.error else None
    status = wf.status
    if error_name == "network error":
        reason, hint = l10n["menu_err_network"], l10n["menu_hint_network"]
    elif error_name == "status code error":
        if status == 404:
            reason, hint = l10n["menu_err_404"], l10n["menu_hint_check_url"]
        elif status in (401, 403):
            reason, hint = l10n["menu_err_403"] % status, l10n["menu_hint_403"]
        elif status >= 500:
            reason, hint = l10n["menu_err_5xx"] % status, l10n["menu_hint_network"]
        else:
            reason, hint = l10n["menu_err_status"] % status, l10n["menu_hint_check_url"]
    # None: a web page without a feed to sniff
    elif error_name in ("feed invalid", None):
        reason, hint = l10n["menu_err_not_feed"], l10n["menu_hint_not_feed"]
    elif error_name == "URL invalid":
        reason, hint = l10n["menu_err_bad_url"], l10n["menu_hint_check_url"]
    elif error_name == "private network":
        reason, hint = (
            l10n["menu_err_private"],
            l10n["menu_hint_private"] if is_manager else "",
        )
    elif error_name == "body too large":
        reason, hint = l10n["menu_err_too_big"], l10n["menu_hint_check_url"]
    else:
        reason, hint = wf.error.i18n_message(lang).removeprefix("ERROR: "), ""
    return reason, escape_html(hint)


def _short(url: str, limit: int = 60) -> str:
    """A URL to show: without the scheme, at most `limit` characters."""
    m = _SCHEME.match(url)
    url = (url[m.end() :] if m else url).rstrip("/")
    return url if len(url) <= limit else url[: limit - 1] + "…"


_cut = inner.utils.cut_text


def _host(url: str) -> str:
    with suppress(ValueError):  # e.g. a broken IPv6 literal
        return urlparse(url).hostname or url
    return url


def _ago(minutes: int, lang: Optional[str]) -> str:
    """How long ago, in the largest whole unit."""
    unit = 24 * 60 if minutes >= 24 * 60 else 60 if minutes >= 60 else 1
    return inner.utils.localized_duration(max(minutes // unit, 1) * unit, lang)


def _bare(chat_id: int) -> int:
    return resolve_id(chat_id)[0]


async def _chat_title(chat_id: int) -> str:
    chat = await inner.chats.get_chat(chat_id)
    if chat is not None:
        return chat.title
    link = await inner.chats.ChatLink.filter(chat_id=chat_id).first()
    return link.title if link else str(chat_id)


# ---------------------------------------------------------------- home screens


async def home_screen(
    *,
    lang: Optional[str],
    chat_id: int,
    viewer_id: Optional[int],
    in_chat_id: int,
    thread: Optional[int] = None,
) -> tuple[str, ui.Buttons]:
    """
    The home screen: S0/S1 in the own DM, S1c for a chat managed from a DM, S14 in a group.

    :param chat_id: the chat managed (checked by the gatekeeper)
    :param viewer_id: who looks at it (the manager sees the admin button)
    :param in_chat_id: where the screen is shown
    :param thread: the forum topic the screen is shown in (S14)
    """
    if in_chat_id < 0:
        return await _group_card(lang, chat_id, thread)
    if chat_id != in_chat_id:
        return await _chat_home(lang, chat_id)
    return await _own_home(lang, chat_id, viewer_id in env.MANAGER)


async def _own_home(
    lang: Optional[str], chat_id: int, is_manager: bool
) -> tuple[str, ui.Buttons]:
    l10n = i18n[lang]
    subs = await inner.utils.count_sub(chat_id)
    chats = await inner.chats.ChatLink.filter(user_id=chat_id).count()
    add = ui.btn(l10n["menu_btn_add"], "a", style="primary")
    help_ = Button.inline(l10n["menu_btn_help"], "help")
    admin = Button.inline(l10n["menu_btn_admin"], "ad:h") if is_manager else None
    if not subs and not chats:  # S0
        return l10n["menu_welcome_html"], ui.grid(
            add,
            (
                ui.btn(l10n["menu_btn_connect_channel"], "pc"),
                ui.btn(l10n["menu_btn_connect_group"], "pg"),
            ),
            (ui.btn(l10n["menu_btn_lang"], "lg"), help_),
            admin,
        )
    active = await inner.utils.count_sub(chat_id, state=1)
    text = l10n["menu_home_html"] % {"subs": subs, "active": active, "chats": chats}
    return text, ui.grid(
        add,
        (
            Button.inline(l10n["menu_btn_my_feeds"], "get_set_page|1"),
            ui.btn(l10n["menu_btn_chats"], "c"),
        ),
        (ui.btn(l10n["menu_btn_mass"], "ma"), ui.btn(l10n["menu_btn_lang"], "lg")),
        (admin, help_),
    )


async def _chat_home(
    lang: Optional[str], chat_id: int
) -> tuple[str, ui.Buttons]:  # S1c
    l10n = i18n[lang]
    chats = inner.chats
    tail = tail_for(chat_id)
    chat = await chats.get_chat(chat_id)
    link = None if chat else await chats.ChatLink.filter(chat_id=chat_id).first()
    title = escape_html(chat.title if chat else link.title if link else chat_id)
    kind = chats.kind_of(chat) if chat else link.kind if link else chats.KIND_GROUP
    subs = await inner.utils.count_sub(chat_id)
    active = await inner.utils.count_sub(chat_id, state=1)
    no_rights = chat is None or not chats.can_post(chat)
    if kind == chats.KIND_CHANNEL:
        username = getattr(chat, "username", None)
        text = l10n["menu_chat_channel_html"] % {
            "title": title,
            "username": f" · @{username}" if username else "",
            "subs": subs,
            "active": active,
        }
        if no_rights:
            text += "\n" + escape_html(l10n["menu_chat_no_rights"])
    else:
        text = l10n["menu_chat_group_html"] % {
            "title": title,
            "forum": l10n["menu_chat_forum_mark"] if kind == chats.KIND_FORUM else "",
            "subs": subs,
            "active": active,
        }

    forum_row = None
    if kind == chats.KIND_FORUM:
        user = await db.User.get_or_none(id=chat_id)
        label = await chats.topic_label(
            chat_id, user.default_message_thread_id if user else None, lang
        )
        forum_row = (
            ui.btn(
                l10n["menu_btn_default_topic"]
                % _cut(label or l10n["menu_topic_general"], 24),
                "tp",
                0,
                tail=tail,
            ),
            ui.btn(l10n["menu_btn_by_topic"], "lt", tail=tail),
        )
    paused = subs - active
    rights_link = ui.bot_link(
        kind="startchannel" if kind == chats.KIND_CHANNEL else "startgroup"
    )
    return text, ui.grid(
        ui.btn(l10n["menu_btn_add_here"], "a", tail=tail, style="primary"),
        (
            Button.inline(l10n["menu_btn_chat_feeds"], f"get_set_page|1{tail}"),
            ui.btn(l10n["menu_btn_mass_short"], "ma", tail=tail),
        ),
        forum_row,
        Button.inline(
            l10n["menu_btn_resume_n"] % paused,
            f"activate_all_subs{tail}",
            style="success",
        )
        if paused and not active
        else None,
        (
            ui.btn(l10n["menu_btn_chat_lang"], "lg", tail=tail),
            ui.copy_btn(l10n["menu_btn_copy_chat_id"], str(chat_id)),
        ),
        (
            ui.btn(l10n["menu_btn_refresh"], "rf", tail=tail),
            Button.url(l10n["menu_btn_grant_rights"], rights_link)
            if no_rights
            else None,
        ),
        ui.btn(l10n["menu_btn_disconnect"], "dc", tail=tail, style="danger"),
        ui.btn(l10n["menu_btn_back_chats"], "c"),
    )


async def _group_card(
    lang: Optional[str], chat_id: int, thread: Optional[int]
) -> tuple[str, ui.Buttons]:  # S14
    l10n = i18n[lang]
    chat = await inner.chats.get_chat(chat_id)
    bare = _bare(chat_id)
    if chat is not None and chat.broadcast:  # the menu of a channel lives in a DM
        return escape_html(l10n["menu_channel_dm"]), ui.grid(
            Button.url(l10n["menu_btn_open"], ui.bot_link(f"g{bare}"))
        )
    name = escape_html(chat.title if chat else chat_id)
    total = await inner.utils.count_sub(chat_id)
    default_btn = None
    if chat is not None and chat.forum:
        label = await inner.chats.topic_label(chat_id, thread, lang)
        here = await (
            inner.utils.count_sub(chat_id, message_thread_id=thread)
            if thread
            else inner.utils.count_sub(chat_id, message_thread_id__isnull=True)
        )
        text = l10n["menu_group_card_forum_html"] % {
            "chat": name,
            "topic": escape_html(label),
            "here": here,
            "total": total,
        }
        user = await db.User.get_or_none(id=chat_id)
        default = user.default_message_thread_id if user else None
        default_btn = (
            ui.disabled(l10n["menu_btn_default_here_done"])
            if (default if default and default > 1 else None) == thread
            else ui.btn(l10n["menu_btn_default_here"], "dt")
        )
        feeds = ui.btn(l10n["menu_btn_feeds_here"], "l", thread or 0, page=1)
        payload = f"t{bare}_{thread}" if thread else f"g{bare}"
    else:
        text = l10n["menu_group_card_html"] % {"chat": name, "total": total}
        feeds = Button.inline(l10n["menu_btn_feeds_here"], "get_set_page|1")
        payload = f"g{bare}"
    return text, ui.grid(
        ui.btn(l10n["menu_btn_add_here"], "a", style="primary"),
        (default_btn, feeds),
        Button.url(l10n["menu_btn_settings_dm"], ui.bot_link(payload)),
        ui.btn(l10n["menu_btn_close"], "x"),
    )


async def show_home(
    event: TypeEventCollectionMsgOrCb,
    *,
    lang: Optional[str],
    chat_id: int,
    toast: Optional[str] = None,
    edit: Optional[bool] = None,
) -> None:
    """Show the home screen that fits where the event came from (edit for a callback, else a new message)."""
    thread = None
    if event.is_group:
        msg = (
            await event.get_message()
            if isinstance(event, TypeEventCb)
            else event.message
        )
        thread = inner.chats.thread_of(msg)
    text, buttons = await home_screen(
        lang=lang,
        chat_id=chat_id,
        viewer_id=event.sender_id,
        in_chat_id=event.chat_id,
        thread=thread,
    )
    await ui.show(event, text, buttons, toast=toast, edit=edit)


# ---------------------------------------------------------------- preview (S3 / S3e)


def _error_card(
    url: str,
    reason: str,
    hint: str,
    lang: Optional[str],
    *,
    tail: str = "",
    retry: bool = True,
) -> tuple[str, ui.Buttons]:
    """S3e; the first text link is the URL to retry (``m:rp``)."""
    l10n = i18n[lang]
    text = l10n["menu_err_html"] % {
        "reason": escape_html(reason),
        "url": html.escape(url, quote=True),
        "short": escape_html(_short(url)),
        "hint": hint,
    }
    return text.rstrip(), ui.grid(
        (
            ui.btn(l10n["menu_btn_retry"], "rp", tail=tail, style="primary")
            if retry
            else None,
            ui.btn(l10n["menu_btn_close"], "x"),
        )
    )


async def _feed_card(
    event: TypeEventCollectionMsgOrCb,
    wf: web.WebFeed,
    sniffed_from: Optional[str],
    *,
    lang: Optional[str],
    first_target: Optional[int],
) -> tuple[str, ui.Buttons]:
    """S3; the first text link is the URL of the feed (``m:s`` subscribes it)."""
    l10n = i18n[lang]
    rss_d = wf.rss_d
    feed_url = wf.url
    # straight from the feed: a hostile one may make the card longer than a message
    title = (await ensure_plain(rss_d.feed.get("title") or "") or feed_url)[:256]
    per_day, ago = feed_stats(rss_d.entries, datetime.now(timezone.utc))
    lines = [
        f"📰 <b>{escape_html(title)}</b>",
        f'🔗 <a href="{html.escape(feed_url, quote=True)}">{escape_html(_short(feed_url))}</a>',
        escape_html(
            l10n["menu_preview_freq"]
            % {"per_day": "<1" if per_day < 1 else round(per_day), "ago": _ago(ago, lang)}
            if ago is not None
            else l10n["menu_preview_freq_unknown"]
        ),
    ]
    titles = [await ensure_plain(e.get("title") or "") for e in rss_d.entries[:3]]
    if titles := [t for t in titles if t]:
        lines.append(
            "<blockquote>"
            + "\n".join(f"• {escape_html(t[:80])}" for t in titles)
            + "</blockquote>"
        )
    if sniffed_from:
        lines.append(escape_html(l10n["menu_preview_sniffed"] % _short(sniffed_from)))

    # where the feed may go: this DM, the chat it was asked for, the chats of the user
    dm = event.chat_id
    names = {dm: l10n["menu_dest_dm"]}
    names.update(
        (link.chat_id, link.title)
        for link in await inner.chats.ChatLink.filter(user_id=event.sender_id)
    )
    if first_target and first_target not in names:
        names[first_target] = await _chat_title(first_target)
    subscribed = set(
        await db.Sub.filter(
            feed__link=feed_url, user_id__in=list(names), state=1
        ).values_list("user_id", flat=True)
    )
    if subscribed:
        lines.append(
            escape_html(
                l10n["menu_preview_already"]
                % ", ".join(n for i, n in names.items() if i in subscribed)
            )
        )
    lines += ["", escape_html(l10n["menu_preview_where"])]

    rows = []
    if first_target:
        target_title = _cut(names[first_target])
        rows.append(
            ui.disabled(f"✔️ {target_title}")
            if first_target in subscribed
            else ui.btn(
                l10n["menu_btn_to_chat"] % target_title,
                "s",
                tail=tail_for(first_target),
                style="success",
            )
        )
    rows.append(
        ui.disabled(l10n["menu_btn_already_dm"])
        if dm in subscribed
        else ui.btn(
            l10n["menu_btn_me_dm" if first_target else "menu_btn_here_dm"],
            "s",
            style=None if first_target else "success",
        )
    )
    chat_buttons = []
    for link in await inner.chats.recent_links(event.sender_id):
        if link.chat_id == first_target:
            continue
        name = _cut(link.title)
        chat_buttons.append(
            ui.disabled(f"✔️ {name}")
            if link.chat_id in subscribed
            else ui.btn(
                f"{'📣' if link.kind == inner.chats.KIND_CHANNEL else '👥'} {name}",
                "s",
                tail=tail_for(link.chat_id),
            )
        )
    rows += [tuple(chat_buttons[i : i + 2]) for i in range(0, len(chat_buttons), 2)]
    rows += [
        (
            ui.btn(l10n["menu_btn_other_channel"], "pc", 1),
            ui.btn(l10n["menu_btn_other_group"], "pg", 1),
        ),
        ui.btn(l10n["menu_btn_no_thanks"], "x"),
    ]
    return "\n".join(lines), ui.grid(*rows)


async def _preview_card(
    event: TypeEventCollectionMsgOrCb,
    url: str,
    *,
    lang: Optional[str],
    first_target: Optional[int],
) -> tuple[str, ui.Buttons]:
    is_manager = event.sender_id in env.MANAGER
    tail = tail_for(first_target) if first_target else ""
    if telegram_channel_name(url):  # nothing to fetch: a channel page is no feed
        reason, hint = explain_feed_error(
            web.WebFeed(url=url, ori_url=url), lang, is_manager
        )
        return _error_card(url, reason, hint, lang, retry=False)
    wf = await web.feed_get(url, verbose=False)
    sniffed_from = None
    if wf.rss_d is None and wf.status == 200 and wf.content:
        if feed_url := await inner.sub.feed_sniffer(wf.url, wf.content):
            sniffed_from = wf.url
            wf = await web.feed_get(feed_url, verbose=False)
    if wf.rss_d is None:
        reason, hint = explain_feed_error(wf, lang, is_manager)
        return _error_card(url, reason, hint, lang, tail=tail)
    return await _feed_card(
        event, wf, sniffed_from, lang=lang, first_target=first_target
    )


async def preview(
    event: TypeEventCollectionMsgOrCb,
    url: str,
    *,
    lang: Optional[str],
    first_target: Optional[int] = None,
) -> None:
    """
    S3, or S3e on failure: a new message (the callback message for a callback) showing the feed found at url.

    :param first_target: the chat the feed was asked for (``add`` with a tail), offered first
    """
    loading = i18n[lang]["menu_preview_loading"] % escape_html(_host(url))
    if isinstance(event, TypeEventCb):  # m:rp: in place
        await event.edit(loading, buttons=None, parse_mode="html")
        edit = event.edit
    else:
        edit = (await event.respond(loading, parse_mode="html")).edit
    text, buttons = await _preview_card(
        event, url, lang=lang, first_target=first_target
    )
    await edit(text, buttons=buttons, parse_mode="html", link_preview=False)


# ---------------------------------------------------------------- subscribing (S4)


async def subscribe_url(
    chat_id: int, url: str, *, lang: Optional[str]
) -> tuple[Optional[db.Sub], Optional[str]]:
    """
    Subscribe a chat to a feed and put the sub into the topic for new feeds.

    :return: (the sub with feed and user fetched, None) or (None, error text)
    """
    l10n = i18n[lang]
    if await db.Sub.filter(user_id=chat_id, feed__link=url, state=1).exists():
        return None, l10n["menu_toast_already"]
    limit_reached, count, limit, _ = await inner.utils.check_sub_limit(chat_id)
    if limit_reached:
        msg = l10n["sub_limit_reached_prompt"] % (count, limit)
        if db.EffectiveOptions.sub_limit_reached_message:
            msg += f"\n\n{db.EffectiveOptions.sub_limit_reached_message}"
        return None, msg
    result = await inner.sub.subs(chat_id, (url,), lang=lang)
    sub = next((d["sub"] for d in result["sub_d_l"] if d["sub"]), None)
    if sub is None:
        msg = next((d["msg"] for d in result["sub_d_l"] if d["msg"]), None)
        return None, (msg or l10n["internal_error"]).removeprefix("ERROR: ")
    await inner.chats.apply_new_feed_topic(chat_id, (sub.id,))
    return await db.Sub.get(id=sub.id).prefetch_related("feed", "user"), None


async def done_card(
    sub: db.Sub, *, lang: Optional[str], dm_chat_id: int
) -> tuple[str, ui.Buttons]:
    """S4 for a new sub, shown in the DM dm_chat_id."""
    l10n = i18n[lang]
    if not isinstance(sub.feed, db.Feed):
        await sub.fetch_related("feed")
    if not isinstance(sub.user, db.User):
        await sub.fetch_related("user")
    chat_id = sub.user_id
    in_dm = chat_id == dm_chat_id
    tail = "" if in_dm else tail_for(chat_id)
    title = sub.title or sub.feed.title
    rows = []
    if in_dm:
        dest = l10n["menu_dest_dm"]
    else:
        chat = await inner.chats.get_chat(chat_id)
        dest = l10n[
            "menu_dest_channel"
            if chat is not None and chat.broadcast
            else "menu_dest_group"
        ] % (chat.title if chat else await _chat_title(chat_id))
        if chat is not None and chat.forum:
            label = await inner.chats.topic_label(chat_id, sub.message_thread_id, lang)
            dest += f" · 📍 {label}"
            rows.append(
                (
                    ui.btn(
                        l10n["menu_btn_pick_topic"],
                        "tp",
                        sub.id,
                        page=1,
                        tail=tail,
                        style="primary",
                    ),
                    ui.btn(
                        l10n["menu_btn_new_topic"] % title[:30], "tn", sub.id, tail=tail
                    )
                    if inner.chats.can_manage_topics(chat)
                    else None,
                )
            )
        rows.append(ui.btn(l10n["menu_btn_post_latest"], "sm", sub.id, tail=tail))
    interval = sub.interval or sub.user.interval or db.EffectiveOptions.default_interval
    text = l10n["menu_done_html"] % {
        "title": escape_html(title),
        "dest": escape_html(dest),
        "interval": inner.utils.localized_duration(interval, lang),
    }
    if in_dm:
        text += "\n" + escape_html(l10n["menu_done_sample"])
    rows += [
        (
            Button.inline(l10n["menu_btn_configure"], f"set={sub.id}|1{tail}"),
            ui.btn(l10n["menu_btn_add_more"], "a", tail=tail),
        ),
        ui.btn(l10n["menu_btn_home"], "h", tail=tail),
    ]
    return text, ui.grid(*rows)


async def send_latest(sub: db.Sub, *, lang: Optional[str] = None) -> Optional[str]:
    """
    Post the newest entry of the feed of a sub to its chat, formatted as the sub says.

    :return: error text, None if sent
    """
    if not isinstance(sub.feed, db.Feed):
        await sub.fetch_related("feed")
    l10n = i18n[lang]
    wf = await web.feed_get(sub.feed.link, verbose=False)
    if wf.rss_d is None:
        return explain_feed_error(wf, lang, False)[0]
    if not wf.rss_d.entries:
        return l10n["menu_err_no_entries"]
    post = await get_post_from_entry(wf.rss_d.entries[0], sub.feed.title, sub.feed.link)
    try:
        await post.send_formatted_post_according_to_sub(sub)
    # caught here: in the gatekeeper a missing right would look like a lost chat and pause all its subs
    except RPCError as e:
        logger.warning(
            f"Failed to send the latest post of {sub.feed.link} to {sub.user_id}: {e!r}"
        )
        if is_topic_error(e):
            return l10n["menu_err_topic_unavailable"]
        if isinstance(e, UserBlockedErrors):
            return l10n["menu_chat_no_rights"]
        if isinstance(e, FloodError):
            return l10n["flood_wait_prompt"]
        return l10n["internal_error"]
    return None


async def _send_sample(sub: db.Sub, lang: Optional[str]) -> None:
    """The sample post after subscribing in a DM (S4), in the background."""
    try:
        await send_latest(sub, lang=lang)
    except Exception as e:
        logger.warning(
            f"Failed to send a sample post of {sub.feed.link} to {sub.user_id}",
            exc_info=e,
        )


async def _delete_later(
    chat_id: int, ids: Sequence[int], delay: int = CHANNEL_REPLY_TTL
) -> None:
    await asyncio.sleep(delay)
    with suppress(RPCError):
        await env.bot.delete_messages(chat_id, ids)


# ---------------------------------------------------------------- ops


@ui.op("h")
async def op_home(event: TypeEventCb, args, page, *, lang, chat_id, tail):
    await show_home(event, lang=lang, chat_id=chat_id)


@ui.op("a")
async def op_add(event: TypeEventCb, args, page, *, lang, chat_id, tail):
    l10n = i18n[lang]
    if (
        event.is_private and chat_id == event.chat_id
    ):  # S2: the next link in this DM opens a preview
        await ui.show(
            event, l10n["menu_add_html"], ui.grid(ui.btn(l10n["menu_btn_back"], "h"))
        )
        return
    await ui.ask_input(
        event,
        "add",
        lang=lang,
        chat_id=chat_id,
        tail=tail,
        text=l10n["menu_in_add_html"] % escape_html(await _chat_title(chat_id)),
    )


@ui.op("s")
async def op_subscribe(event: TypeEventCb, args, page, *, lang, chat_id, tail):
    url = ui.card_url(
        await event.get_message()
    )  # only a card sent by the bot carries it
    if not url:
        await event.answer(i18n[lang]["action_invalid"], alert=True)
        return
    sub, err = await subscribe_url(chat_id, url, lang=lang)
    if err:  # a message instead if the query has expired meanwhile (a slow site)
        await respond_or_answer(event, err[:200], cache_time=0)  # Telegram limit of an alert
        return
    text, buttons = await done_card(sub, lang=lang, dm_chat_id=event.chat_id)
    await ui.show(event, text, buttons)
    if sub.user_id == event.chat_id:
        env.loop.create_task(_send_sample(sub, lang))


@ui.op("rp")
async def op_retry_preview(event: TypeEventCb, args, page, *, lang, chat_id, tail):
    url = ui.card_url(await event.get_message())
    if not url:
        await event.answer(i18n[lang]["action_invalid"], alert=True)
        return
    await preview(
        event,
        url,
        lang=lang,
        first_target=chat_id if chat_id != event.chat_id else None,
    )


@ui.op("lg")
async def op_lang(event: TypeEventCb, args, page, *, lang, chat_id, tail):  # S13
    buttons, _ = inner.utils.get_lang_buttons(
        callback="set_lang", current_lang=lang, tail=tail
    )
    await ui.show(
        event,
        escape_html(i18n[lang]["select_lang_prompt"]),
        buttons + ui.grid(ui.btn(i18n[lang]["menu_btn_back"], "h", tail=tail)),
    )


@ui.op("sm")
async def op_send_latest(
    event: TypeEventCb, args, page, *, lang, chat_id, tail
):  # sm=<sub>
    sub = await db.Sub.get_or_none(id=int(args[0]), user_id=chat_id).prefetch_related(
        "feed", "user"
    )
    if sub is None:
        await event.answer(i18n[lang]["action_invalid"], alert=True)
        return
    err = await send_latest(sub, lang=lang)
    if err:  # a message instead if the query has expired meanwhile (a slow site)
        await respond_or_answer(event, err[:200], cache_time=0)
        return
    with suppress(QueryIdInvalidError):  # the post itself says it is sent
        await event.answer(i18n[lang]["menu_toast_sent"])


@ui.input_field(
    "add",
    prompt="menu_in_add_html",
    placeholder="menu_in_add_ph",
    url_ok=True,
    files=True,
)
async def input_add(
    event: TypeEventMsg, text: str, p: ui.Pending, *, lang, chat_id
) -> Optional[str]:
    if event.message.document is not None:
        await opml_import.__wrapped__(event, lang=lang, chat_id=chat_id)
        return None
    urls = inner.utils.filter_urls(
        parse_command(normalize_url(text) if _PREVIEW.match(text) else text)
    )
    if not urls:
        return escape_html(i18n[lang]["menu_hint_check_url"])
    if len(urls) == 1 and event.is_private:
        await preview(
            event,
            urls[0],
            lang=lang,
            first_target=chat_id if chat_id != event.chat_id else None,
        )
        return None
    await cmd_sub.__wrapped__(event, lang=lang, chat_id=chat_id, urls=urls)
    return None


# ---------------------------------------------------------------- message handlers


@command_gatekeeper(only_manager=False)
async def cmd_menu(
    event: TypeEventMsg,
    *_,
    lang: Optional[str] = None,
    chat_id: Optional[int] = None,
    **__,
):  # command = /menu [target], /start g<bare>
    chat_id = chat_id or event.chat_id
    if (
        event.is_channel and not event.is_group
    ):  # a post in a channel: point to the DM, then clean up
        text, buttons = await home_screen(
            lang=lang, chat_id=chat_id, viewer_id=None, in_chat_id=event.chat_id
        )
        reply = await respond_to_event(event, text, buttons=buttons, parse_mode="html")
        env.loop.create_task(_delete_later(event.chat_id, (event.message.id, reply.id)))
        return
    await show_home(event, lang=lang, chat_id=chat_id, edit=False)


@command_gatekeeper(only_manager=False)
async def msg_preview(
    event: TypeEventMsg,
    *_,
    lang: Optional[str] = None,
    **__,
):  # a lone link or domain in a DM
    await preview(event, normalize_url(event.pattern_match["url"]), lang=lang)


@command_gatekeeper(only_manager=False)
async def msg_unknown(
    event: TypeEventMsg,
    *_,
    lang: Optional[str] = None,
    **__,
):  # S19, the last handler of DMs
    await ui.show(
        event,
        escape_html(i18n[lang]["menu_unknown"]),
        ui.grid(ui.btn(i18n[lang]["menu_btn_home"], "h", style="primary")),
    )
