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
Admin menu (``ad:*``, a manager's DM only): access mode, options, users, feed test and the env-only settings.
"""

from __future__ import annotations

import asyncio
from math import ceil
from typing import Optional, Union

from telethon.tl import types
from tortoise.functions import Count

from .. import db, env
from ..i18n import i18n
from . import administration, inner, ui
from .types import *
from .utils import escape_html, logger

# append-only: the indexes live in buttons already sent
OPTION_KEYS: tuple[str, ...] = (
    "default_interval",
    "minimal_interval",
    "user_sub_limit",
    "channel_or_group_sub_limit",
    "sub_limit_reached_message",
    "multiuser",
    "lazy_media_validation",
)
PRESETS: dict[str, tuple[int, ...]] = {
    "default_interval": (5, 10, 15, 30, 60, 180),
    "minimal_interval": (1, 3, 5, 10, 15),
    "user_sub_limit": (-1, 10, 25, 50, 100),
    "channel_or_group_sub_limit": (-1, 10, 25, 50, 100),
}
MULTIUSER = OPTION_KEYS.index("multiuser")
LAZY_MEDIA = OPTION_KEYS.index("lazy_media_validation")
USERS_PER_PAGE = 10

# read-only on the env screen; secrets are never shown
ENV_ONLY = (
    "MANAGER_PRIVILEGED",
    "ALLOW_PRIVATE_NETWORKS",
    "NETWORK_ALLOWLIST",
    "HTTP_MAX_BODY_SIZE",
    "TABLE_TO_IMAGE",
    "TRAFFIC_SAVING",
    "RICH_MESSAGES",
    "LOG_FORMAT",
    "ERROR_LOGGING_CHAT",
)


def _key(i: Union[int, str]) -> str:
    """The option key of a button or field index; IndexError for a forged one."""
    i = int(i)
    if not 0 <= i < len(OPTION_KEYS):
        raise IndexError(i)
    return OPTION_KEYS[i]


def fmt_value(key: str, value, lang: Optional[str]) -> str:
    l10n = i18n[lang]
    if key.endswith("_interval"):
        return l10n["menu_minutes"] % value
    if key.endswith("_limit"):
        return l10n["menu_unlimited"] if value < 0 else str(value)
    return str(value)


async def set_option(key: str, value) -> bool:
    """Set an option like /set_option does; False (nothing changed) if out of range."""
    value = db.EffectiveOptions.cast(key, value)
    if not administration.option_in_range(key, value):
        return False
    await db.EffectiveOptions.set(key, value)
    logger.info(f"Set option {key} to {value} in the admin menu")
    await administration.on_option_set(key)
    return True


def _toast(key: str, lang: Optional[str]) -> str:
    l10n = i18n[lang]
    if key == "multiuser":
        return l10n["menu_toast_open" if db.EffectiveOptions.multiuser else "menu_toast_private"]
    return l10n["menu_saved"]


async def admin_screen(*, lang: Optional[str]) -> tuple[str, ui.Buttons]:
    """S16."""
    l10n = i18n[lang]
    opts = db.EffectiveOptions
    multiuser = opts.multiuser
    # env.MULTIUSER follows the option: the env value is only the default now
    env_multiuser = opts.default_options["multiuser"]
    overridden = multiuser != env_multiuser
    if multiuser:
        access = l10n["menu_admin_access_open"]
    else:
        approved = await db.User.filter(id__gt=0, state__gte=1).count()
        access = l10n["menu_admin_access_private"] % approved
    if overridden:
        access += "\n" + l10n["menu_admin_overridden"] % env_multiuser
    di, mi, ul, cl = (fmt_value(k, opts.get(k), lang) for k in OPTION_KEYS[:4])
    text = l10n["menu_admin_html"] % {
        "access": access,
        "di": di,
        "mi": mi,
        "ul": ul,
        "cl": cl,
        "users": await db.User.filter(id__gt=0).count(),
        "chats": await db.User.filter(id__lt=0).count(),
        "subs": await db.Sub.all().count(),
        "feeds": await db.Feed.filter(state=1).count(),
        "version": escape_html(env.VERSION),
    }
    lazy = opts.lazy_media_validation
    buttons = ui.grid(
        (
            ui.abtn(l10n["menu_btn_make_private"], "v", MULTIUSER, 0)
            if multiuser
            else ui.abtn(l10n["menu_btn_open_all"], "mu"),
            ui.abtn(l10n["menu_btn_reset_env"], "r", MULTIUSER) if overridden else None,
        ),
        (
            ui.abtn(l10n["menu_btn_opt_default_interval"] % di, "o", 0),
            ui.abtn(l10n["menu_btn_opt_minimal_interval"] % mi, "o", 1),
        ),
        (
            ui.abtn(l10n["menu_btn_opt_user_limit"] % ul, "o", 2),
            ui.abtn(l10n["menu_btn_opt_chat_limit"] % cl, "o", 3),
        ),
        ui.abtn(l10n["menu_btn_opt_limit_msg"], "in", "o", 4),
        ui.abtn(
            l10n["menu_btn_opt_lazy_media"] % l10n["menu_on" if lazy else "menu_off"],
            "v",
            LAZY_MEDIA,
            1 - lazy,
        ),
        (
            ui.abtn(l10n["menu_btn_users"], "u", page=1),
            ui.abtn(l10n["menu_btn_find_user"], "in", "uq", 0),
        ),
        (
            ui.abtn(l10n["menu_btn_test_feed"], "in", "tf", 0),
            ui.abtn(l10n["menu_btn_env"], "e"),
        ),
        ui.btn(l10n["menu_btn_home"], "h"),
    )
    return text, buttons


def option_screen(i: int, *, lang: Optional[str]) -> tuple[str, ui.Buttons]:
    """S16o: presets of an option, a custom value and a reset."""
    l10n = i18n[lang]
    key = _key(i)
    value = db.EffectiveOptions.get(key)
    default = db.EffectiveOptions.default_options[key]
    text = l10n["menu_admin_option_html"] % {
        "name": l10n[f"menu_opt_{key}"],
        "value": fmt_value(key, value, lang),
        "default": l10n["menu_admin_default_mark"] if value == default else "",
    }
    presets = [
        ui.disabled(f"✓ {fmt_value(key, v, lang)}")
        if v == value
        else ui.abtn(fmt_value(key, v, lang), "v", i, v)
        for v in PRESETS[key]
    ]
    buttons = ui.grid(
        *inner.utils.arrange_grid(presets, columns=3),
        (
            ui.abtn(l10n["menu_btn_custom"], "in", "o", i),
            ui.abtn(l10n["menu_btn_reset_default"], "r", i) if value != default else None,
        ),
        ui.abtn(l10n["menu_btn_back"], "h"),
    )
    return text, buttons


def _user_name(entity, user_id: int) -> str:
    if isinstance(entity, types.User):
        name = " ".join(filter(None, (entity.first_name, entity.last_name)))
        name = name or (f"@{entity.username}" if entity.username else "")
        if name:
            return name[:32]
    return str(user_id)


async def users_screen(page: int, *, lang: Optional[str]) -> tuple[str, ui.Buttons]:
    """S16u: users (not chats), the recently active first."""
    l10n = i18n[lang]
    total = await db.User.filter(id__gt=0).count()
    page_count = max(1, ceil(total / USERS_PER_PAGE))
    page = min(max(page, 1), page_count)
    users = (
        await db.User.filter(id__gt=0)
        .annotate(n=Count("subs"))
        .order_by("-updated_at")
        .offset((page - 1) * USERS_PER_PAGE)
        .limit(USERS_PER_PAGE)
    )
    entities = await asyncio.gather(
        *(env.bot.get_entity(u.id) for u in users), return_exceptions=True
    )
    rows = []
    for u, entity in zip(users, entities):
        badge = (
            "👑"
            if u.id in env.MANAGER
            else "✅" if u.state >= 1 else "🚫" if u.state < 0 else "👤"
        )
        rows.append(ui.abtn(f"{badge} {_user_name(entity, u.id)} · {u.n}", "ui", u.id))
    buttons = ui.grid(
        *rows,
        inner.utils.get_page_buttons(page, page_count, "ad:u", lang=lang)
        if page_count > 1
        else None,
        ui.abtn(l10n["menu_btn_back"], "h"),
    )
    return l10n["menu_admin_users_html"] % total, buttons


def _env_value(value) -> str:
    if isinstance(value, bool):
        return str(int(value))
    if isinstance(value, (list, tuple, set)):
        return ", ".join(map(str, value)) or "—"
    return "—" if value is None or value == "" else str(value)


def env_screen(*, lang: Optional[str]) -> tuple[str, ui.Buttons]:
    """S16e: the settings only the environment changes (the env values, not the ones set in the menu)."""
    l10n = i18n[lang]
    defaults = db.EffectiveOptions.default_options
    rows = (
        ("MULTIUSER", defaults["multiuser"]),
        ("LAZY_MEDIA_VALIDATION", defaults["lazy_media_validation"]),
        *((name, getattr(env, name, None)) for name in ENV_ONLY),
        # the scheme only: the URL holds the password
        ("DATABASE_URL", (getattr(env, "DATABASE_URL", None) or "").partition(":")[0]),
        *(
            (name, l10n["menu_env_set" if getattr(env, attr, None) else "menu_env_unset"])
            for name, attr in (("T_PROXY", "TELEGRAM_PROXY"), ("R_PROXY", "R_PROXY"))
        ),
        ("TELEGRAPH_TOKEN", len(getattr(env, "TELEGRAPH_TOKEN", None) or ())),
    )
    lines = "\n".join(
        f"<code>{name}</code> = {escape_html(_env_value(value))}" for name, value in rows
    )
    return l10n["menu_admin_env_html"] % lines, ui.grid(ui.abtn(l10n["menu_btn_back"], "h"))


# ---------------------------------------------------------------- ops (ad:<op>)


@ui.op("h", admin=True)
async def op_admin(event: TypeEventCb, args, page, *, lang, chat_id, tail):
    await ui.show(event, *await admin_screen(lang=lang))


@ui.op("mu", admin=True)
async def op_open_confirm(event: TypeEventCb, args, page, *, lang, chat_id, tail):
    l10n = i18n[lang]
    limit = fmt_value("user_sub_limit", db.EffectiveOptions.user_sub_limit, lang)
    await ui.show(
        event,
        l10n["menu_admin_open_confirm_html"] % limit,
        ui.grid(
            (
                ui.abtn(l10n["menu_btn_open_yes"], "v", MULTIUSER, 1, style="danger"),
                ui.abtn(l10n["menu_btn_no"], "h"),
            )
        ),
    )


@ui.op("v", admin=True)
async def op_set(event: TypeEventCb, args, page, *, lang, chat_id, tail):  # v=<option index>,<value>
    key = _key(args[0])
    if not await set_option(key, int(args[1])):
        await event.answer(i18n[lang]["menu_err_value_range"], alert=True)
        return
    await ui.show(event, *await admin_screen(lang=lang), toast=_toast(key, lang))


@ui.op("o", admin=True)
async def op_option(event: TypeEventCb, args, page, *, lang, chat_id, tail):  # o=<option index>
    if _key(args[0]) not in PRESETS:
        raise ValueError(args[0])
    await ui.show(event, *option_screen(int(args[0]), lang=lang))


@ui.op("r", admin=True)
async def op_reset(event: TypeEventCb, args, page, *, lang, chat_id, tail):  # r=<option index>
    key = _key(args[0])
    await db.EffectiveOptions.reset(key)
    logger.info(f"Reset option {key} in the admin menu")
    await administration.on_option_set(key)
    await ui.show(event, *await admin_screen(lang=lang), toast=_toast(key, lang))


@ui.op("u", admin=True)
async def op_users(event: TypeEventCb, args, page, *, lang, chat_id, tail):  # u|<page>
    await ui.show(event, *await users_screen(page, lang=lang))


@ui.op("ui", admin=True)
async def op_user(event: TypeEventCb, args, page, *, lang, chat_id, tail):  # ui=<user id>
    if not (user_id := int(args[0])):
        raise ValueError("No user 0")  # the router answers action_invalid
    await administration.cmd_user_info_or_callback_set_user.__wrapped__(
        event, lang=lang, user_id=user_id
    )


@ui.op("e", admin=True)
async def op_env(event: TypeEventCb, args, page, *, lang, chat_id, tail):
    await ui.show(event, *env_screen(lang=lang))


# ---------------------------------------------------------------- input fields (ad:in=<field>,<arg>)


@ui.input_field("o", prompt="menu_in_option", placeholder="menu_in_option_ph", admin=True)
async def in_option(event: TypeEventMsg, text: str, p: ui.Pending, *, lang, chat_id) -> Optional[str]:
    key = _key(p.arg)
    if isinstance(db.EffectiveOptions.default_options[key], str):
        value = "" if text == "-" else text[:1024]  # '-' clears; the text is appended to a message
    else:
        try:
            value = int(text)
        except ValueError:
            return i18n[lang]["menu_err_not_int"]
    if not await set_option(key, value):
        return i18n[lang]["menu_err_value_range"]
    await ui.replace_card(event, p, *await admin_screen(lang=lang), lang=lang)
    return None


@ui.input_field("sl", prompt="menu_in_sub_limit", admin=True)
async def in_sub_limit(event: TypeEventMsg, text: str, p: ui.Pending, *, lang, chat_id) -> Optional[str]:
    try:
        sub_limit = int(text)
    except ValueError:
        return i18n[lang]["menu_err_not_int"]
    await administration.set_sub_limit(p.arg, sub_limit)
    await administration.cmd_user_info_or_callback_set_user.__wrapped__(event, user_id=p.arg, lang=lang)
    return None


@ui.input_field("uq", prompt="menu_in_user_query", admin=True)
async def in_user_query(event: TypeEventMsg, text: str, p: ui.Pending, *, lang, chat_id) -> Optional[str]:
    query: Union[int, str] = text.lstrip("@")
    try:
        query = int(query)
    except ValueError:
        pass
    if not query:  # 0 or '@' alone: user_info would take the command text instead
        return i18n[lang]["user_not_found"]
    await administration.cmd_user_info_or_callback_set_user.__wrapped__(event, user_id=query, lang=lang)
    return None


@ui.input_field("tf", prompt="menu_in_test_feed", admin=True, url_ok=True)
async def in_test_feed(event: TypeEventMsg, text: str, p: ui.Pending, *, lang, chat_id) -> Optional[str]:
    err = await administration.test_feed(event.chat_id, text, lang)
    return escape_html(err) if err else None
