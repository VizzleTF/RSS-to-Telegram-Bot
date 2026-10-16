#  RSS to Telegram Bot
#  Copyright (C) 2021-2024  Rongrong <i@rong.moe>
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

from collections.abc import Iterable
from itertools import chain
from typing import Optional, Union

from telethon import Button
from telethon.tl.types import KeyboardInlineButton

from ... import db, env
from ...i18n import i18n
from ...parsing.utils import escape_hashtags
from .utils import (
    activate_or_deactivate_sub,
    arrange_grid,
    construct_hashtags,
    copy_button,
    escape_html,
    localized_duration,
    logger,
    update_interval,
)

SUB_OPTIONS_EXHAUSTIVE_VALUES = {
    "notify": (1, 0),
    "send_mode": (0, 1, 2, -1),
    "link_preview": (0, 1, -1),
    "display_media": (0, 1, -1),
    "display_author": (0, 1, -1),
    "display_via": (0, 1, -3, -1, -4, -2),
    "display_title": (0, 1, -1),
    "display_entry_tags": (1, -1),
    "style": (0, 1),
}

FALLBACK_TO_USER_DEFAULT_EMOJI = "↩️"


class TooManyHashtagsError(ValueError):
    pass


async def get_sub_info(
    sub: db.Sub,
    lang: Optional[str] = None,
    additional_guide: bool = False,
    topic_label: Optional[str] = None,
) -> str:
    """
    HTML text of a sub card.

    :param topic_label: the forum topic of the sub (plain text), None if the chat is not a forum
    """
    if not isinstance(sub.feed, db.Feed):
        await sub.fetch_related("feed")
    details = "\n".join(
        filter(
            None,
            (
                f"{i18n[lang]['subscription_title']}: {escape_html(sub.title)}"
                if sub.title
                else "",
                f"{i18n[lang]['hashtags']}: {escape_html(construct_hashtags(sub.tags))}"
                if sub.tags
                else "",
                i18n[lang]["menu_sub_topic_line"] % escape_html(topic_label)
                if topic_label
                else "",
            ),
        )
    )
    return (
        f"<b>{i18n[lang]['subscription_info']}</b>\n\n"
        f"{i18n[lang]['feed_title']}: {escape_html(sub.feed.title)}\n"
        # the Basic-auth password of a feed: the card may be shown in a group
        f"{i18n[lang]['feed_url']}: {escape_html(env.mask_secrets(sub.feed.link))}"
        + (f"\n\n{details}" if details else "")
        + (
            f"\n\n{i18n[lang]['default_emoji_header_description'] % (FALLBACK_TO_USER_DEFAULT_EMOJI,)}"
            if additional_guide
            else ""
        )
        + (
            f"\n\n{i18n[lang]['read_formatting_settings_guidebook_html']}"
            if additional_guide
            else ""
        )
    )


# noinspection DuplicatedCode
async def get_customization_buttons(
    sub_or_user: Union[db.Sub, db.User],
    lang: Optional[str] = None,
    page: Optional[int] = None,
    tail: str = "",
    section: str = "main",
    topic_label: Optional[str] = None,
) -> tuple[tuple[KeyboardInlineButton, ...], ...]:
    """
    Buttons of a sub card, or of the default settings of a user or chat (every option in one card).

    :param section: of a sub card: 'main' (state, topic, title, interval...) or 'fmt' (formatting options)
    :param topic_label: the forum topic of the sub (plain text), None if the chat is not a forum
    """
    page = page or 1
    is_user = isinstance(sub_or_user, db.User)
    if is_user:
        interval_d = length_limit_d = notify_d = send_mode_d = link_preview_d = (
            display_media_d
        ) = display_author_d = display_via_d = display_title_d = (
            display_entry_tags_d
        ) = style_d = False
        all_default = None
    else:
        if not isinstance(sub_or_user.user, db.User):
            await sub_or_user.fetch_related("user")
        interval_d = sub_or_user.interval is None
        length_limit_d = sub_or_user.length_limit == -100
        notify_d = sub_or_user.notify == -100
        send_mode_d = sub_or_user.send_mode == -100
        link_preview_d = sub_or_user.link_preview == -100
        display_media_d = sub_or_user.display_media == -100
        display_author_d = sub_or_user.display_author == -100
        display_via_d = sub_or_user.display_via == -100
        display_title_d = sub_or_user.display_title == -100
        display_entry_tags_d = sub_or_user.display_entry_tags == -100
        style_d = sub_or_user.style == -100
        all_default = all(
            (
                interval_d,
                length_limit_d,
                notify_d,
                send_mode_d,
                link_preview_d,
                display_media_d,
                display_author_d,
                display_via_d,
                display_title_d,
                display_entry_tags_d,
                style_d,
            )
        )
    interval = sub_or_user.user.interval if interval_d else sub_or_user.interval
    length_limit = (
        sub_or_user.user.length_limit if length_limit_d else sub_or_user.length_limit
    )
    notify = sub_or_user.user.notify if notify_d else sub_or_user.notify
    send_mode = sub_or_user.user.send_mode if send_mode_d else sub_or_user.send_mode
    link_preview = (
        sub_or_user.user.link_preview if link_preview_d else sub_or_user.link_preview
    )
    display_media = (
        sub_or_user.user.display_media if display_media_d else sub_or_user.display_media
    )
    display_author = (
        sub_or_user.user.display_author
        if display_author_d
        else sub_or_user.display_author
    )
    display_via = (
        sub_or_user.user.display_via if display_via_d else sub_or_user.display_via
    )
    display_title = (
        sub_or_user.user.display_title if display_title_d else sub_or_user.display_title
    )
    display_entry_tags = (
        sub_or_user.user.display_entry_tags
        if display_entry_tags_d
        else sub_or_user.display_entry_tags
    )
    style = sub_or_user.user.style if style_d else sub_or_user.style
    interval_text = localized_duration(interval or db.EffectiveOptions.default_interval, lang)
    # an action of callback_set: "set_default=<action>" for a user, "set=<id>,<action>|<page>" for a sub
    data = (
        (lambda action: f"set_default={action}{tail}")
        if is_user
        else (lambda action: f"set={sub_or_user.id},{action}|{page}{tail}")
    )

    def option(name: str, value: str, use_default: bool, action: str = None):
        return Button.inline(
            f"{i18n[lang][name]}: "
            + (FALLBACK_TO_USER_DEFAULT_EMOJI if use_default else "")
            + value,
            data=data(action or name),
        )

    format_rows = (
        (option("send_mode", i18n[lang][f"send_mode_{send_mode}"], send_mode_d),),
        (
            option(
                "length_limit",
                # the effective value: a sub using the default holds -100
                str(length_limit)
                if length_limit
                else i18n[lang]["length_limit_unlimited"],
                length_limit_d,
            ),
        ),
        (
            option(
                "display_media",
                i18n[lang][f"display_media_{display_media}"],
                display_media_d,
            ),
        ),
        (
            option(
                "display_title",
                i18n[lang][f"display_title_{display_title}"],
                display_title_d,
            ),
        ),
        (
            option(
                "display_entry_tags",
                i18n[lang][f"display_entry_tags_{display_entry_tags}"],
                display_entry_tags_d,
            ),
        ),
        (
            option(
                "display_via", i18n[lang][f"display_via_{display_via}"], display_via_d
            ),
        ),
        (
            option(
                "display_author",
                i18n[lang][f"display_author_{display_author}"],
                display_author_d,
            ),
        ),
        (
            option(
                "link_preview",
                i18n[lang][f"link_preview_{link_preview}"],
                link_preview_d,
            ),
            option("style", i18n[lang][f"style_{style}"], style_d),
        ),
    )
    # "m:..." data are ops of the button menu (command.ui), spelt out: inner must not import command.ui
    if is_user:
        return (
            (
                Button.inline(
                    FALLBACK_TO_USER_DEFAULT_EMOJI + i18n[lang]["reset_all_button"],
                    data=f"reset_all_confirm{tail}",
                ),
            ),
            (option("monitor_interval", interval_text, interval_d, "interval"),),
            (
                option(
                    "notification",
                    i18n[lang]["notification_normal" if notify else "notification_muted"],
                    notify_d,
                    "notify",
                ),
            ),
            *format_rows,
            (Button.inline(i18n[lang]["menu_btn_back"], data=f"m:ma{tail}"),),
        )

    sub_id = sub_or_user.id
    if section == "fmt":
        return (
            *format_rows,
            (
                Button.inline(
                    i18n[lang]["menu_btn_back"], data=f"set={sub_id}|{page}{tail}"
                ),
            ),
        )

    if not isinstance(sub_or_user.feed, db.Feed):
        await sub_or_user.fetch_related("feed")
    link = sub_or_user.feed.link
    rows = (
        (
            Button.inline(i18n[lang]["menu_btn_pause"], data=data("activate"))
            if sub_or_user.state == 1
            else Button.inline(
                i18n[lang]["menu_btn_resume"], data=data("activate"), style="success"
            ),
            Button.inline(
                i18n[lang]["menu_btn_unsub"],
                data=f"m:us={sub_id}|{page}{tail}",
                style="danger",
            ),
        ),
        (
            Button.inline(
                i18n[lang]["menu_btn_topic"] % topic_label,
                data=f"m:tp={sub_id}|{page}{tail}",
            ),
        )
        if topic_label is not None
        else None,
        (
            Button.inline(
                i18n[lang]["menu_btn_title"], data=f"m:in=t,{sub_id}|{page}{tail}"
            ),
            Button.inline(
                i18n[lang]["menu_btn_hashtags"], data=f"m:in=h,{sub_id}|{page}{tail}"
            ),
        ),
        (
            Button.inline(
                "⏱ "
                + (FALLBACK_TO_USER_DEFAULT_EMOJI if interval_d else "")
                + interval_text,
                data=data("interval"),
            ),
            Button.inline(
                (FALLBACK_TO_USER_DEFAULT_EMOJI if notify_d else "")
                + i18n[lang]["menu_btn_notify_on" if notify else "menu_btn_notify_off"],
                data=data("notify"),
            ),
        ),
        (Button.inline(i18n[lang]["menu_btn_format"], data=data("fmt")),),
        (
            Button.inline(
                FALLBACK_TO_USER_DEFAULT_EMOJI + i18n[lang]["use_user_default_button"],
                data=f"reset={sub_id}|{page}{tail}",
            ),
        )
        if not all_default
        else None,
        (
            Button.inline(
                i18n[lang]["menu_btn_send_latest"], data=f"m:sm={sub_id}{tail}"
            ),
            # None when the URL is too long to copy or carries a password
            copy_button(
                i18n[lang]["menu_btn_copy_url"],
                link if env.mask_secrets(link) == link else None,
            ),
        ),
        (
            Button.inline(
                i18n[lang]["menu_btn_back"], data=f"get_set_page|{page}{tail}"
            ),
        ),
    )
    return tuple(tuple(filter(None, row)) for row in rows if row)


async def get_set_interval_buttons(
    sub_or_user: Union[db.Sub, int],
    lang: Optional[str] = None,
    page: Optional[int] = None,
    tail: str = "",
) -> tuple[tuple[KeyboardInlineButton, ...], ...]:
    is_user = isinstance(sub_or_user, db.User)
    page = page or 1

    minimal_interval: int = db.EffectiveOptions.minimal_interval

    columns = 4
    buttons_in_minute_and_hour_count = sum(
        interval >= minimal_interval
        for interval in chain(range(1, 5), range(5, 61, 5), range(2 * 60, 24 * 60, 60))
    )
    buttons_in_day_count = columns - buttons_in_minute_and_hour_count % columns

    buttons = (
        (
            None
            if is_user
            else (
                Button.inline(
                    FALLBACK_TO_USER_DEFAULT_EMOJI
                    + i18n[lang]["use_user_default_button"],
                    data=f"set={sub_or_user.id},interval,default|{page}{tail}",
                ),
            ),
        )
        + arrange_grid(
            to_arrange=chain(
                (
                    Button.inline(
                        "1h" if interval == 60 else f"{interval}min",
                        data=f"set_default=interval,{interval}{tail}"
                        if is_user
                        else f"set={sub_or_user.id},interval,{interval}|{page}{tail}",
                    )
                    for interval in chain(range(1, 5), range(5, 61, 5))
                    if interval >= minimal_interval
                ),
                (
                    Button.inline(
                        f"{interval}h",
                        data=f"set_default=interval,{interval * 60}{tail}"
                        if is_user
                        else f"set={sub_or_user.id},interval,{interval * 60}|{page}{tail}",
                    )
                    for interval in range(2, 24)
                    if interval * 60 >= minimal_interval
                ),
                (
                    Button.inline(
                        f"{interval}d",
                        data=f"set_default=interval,{interval * 60 * 24}{tail}"
                        if is_user
                        else f"set={sub_or_user.id},interval,{interval * 60 * 24}|{page}{tail}",
                    )
                    for interval in range(1, buttons_in_day_count + 1)
                    if interval * 60 * 24 >= minimal_interval
                ),
            ),
            columns=columns,
        )
        + (
            (
                # the text input of the button menu (command.ui "m:in"), 0: the default interval
                Button.inline(
                    i18n[lang]["set_custom_interval_button"],
                    data=f"m:in=i,{0 if is_user else sub_or_user.id}|{page}{tail}",
                ),
            ),
        )
        + (
            (
                Button.inline(
                    f"< {i18n[lang]['back']}",
                    data=f"set_default{tail}"
                    if is_user
                    else f"set={sub_or_user.id}|{page}{tail}",
                ),
            ),
        )
    )
    return tuple(filter(None, buttons))


async def get_set_length_limit_buttons(
    sub_or_user: Union[db.Sub, db.User],
    lang: Optional[str] = None,
    page: Optional[int] = None,
    tail: str = "",
) -> tuple[tuple[KeyboardInlineButton, ...], ...]:
    is_user = isinstance(sub_or_user, db.User)
    page = page or 1

    length_limit_range = list(range(256, 4096 + 1, 256))

    buttons = (
        (
            None
            if is_user
            else (
                Button.inline(
                    FALLBACK_TO_USER_DEFAULT_EMOJI
                    + i18n[lang]["use_user_default_button"],
                    data=f"set={sub_or_user.id},length_limit,default|{page}{tail}",
                ),
            ),
        )
        + (
            (
                Button.inline(
                    i18n[lang]["length_limit_unlimited"],
                    data=f"set_default=length_limit,0{tail}"
                    if is_user
                    else f"set={sub_or_user.id},length_limit,0|{page}{tail}",
                ),
            ),
        )
        + arrange_grid(
            to_arrange=(
                Button.inline(
                    str(length_limit),
                    data=f"set_default=length_limit,{length_limit}{tail}"
                    if is_user
                    else f"set={sub_or_user.id},length_limit,{length_limit}|{page}{tail}",
                )
                for length_limit in length_limit_range
            ),
            columns=4,
        )
        + (
            (
                Button.inline(
                    f"< {i18n[lang]['back']}",
                    data=f"set_default{tail}"
                    if is_user
                    else f"set={sub_or_user.id},fmt|{page}{tail}",  # back to the formatting section
                ),
            ),
        )
    )
    return tuple(filter(None, buttons))


async def set_interval(
    sub_or_user: Union[db.Sub, db.User], interval: int
) -> Union[db.Sub, db.User]:
    is_user = isinstance(sub_or_user, db.User)

    minimal_interval = db.EffectiveOptions.minimal_interval
    if not isinstance(interval, int) or interval <= 0:
        interval = None
    if interval and interval < minimal_interval:
        interval = minimal_interval
    if interval == sub_or_user.interval:
        return sub_or_user

    sub_or_user.interval = interval
    await sub_or_user.save()

    if is_user:
        subs = await db.Sub.filter(user_id=sub_or_user.id, interval__isnull=True)
        for sub in subs:
            env.loop.create_task(update_interval(sub))
    else:
        await update_interval(sub_or_user)

    return sub_or_user


async def set_length_limit(
    sub_or_user: Union[db.Sub, db.User], length_limit: int
) -> Union[db.Sub, db.User]:
    if length_limit == sub_or_user.length_limit:
        return sub_or_user

    if not 0 <= length_limit <= 4096:
        length_limit = -100 if isinstance(sub_or_user, db.Sub) else 0

    sub_or_user.length_limit = length_limit
    await sub_or_user.save()
    return sub_or_user


async def set_sub_activate(sub: db.Sub) -> db.Sub:
    activated = sub.state == 1
    await activate_or_deactivate_sub(sub.user_id, sub, activate=not activated)

    return sub


async def set_exhaustive_option(
    sub_or_user: Union[db.Sub, db.User], option: str
) -> Union[db.Sub, db.User]:
    if option not in SUB_OPTIONS_EXHAUSTIVE_VALUES:
        raise KeyError(f"Invalid option: {option}")
    valid_values: tuple[int, ...] = SUB_OPTIONS_EXHAUSTIVE_VALUES[option]

    if isinstance(sub_or_user, db.Sub):
        valid_values = (-100,) + valid_values

    old_value = sub_or_user.__getattribute__(option)
    if old_value not in valid_values:
        old_value = valid_values[0]
    index = valid_values.index(old_value)
    new_value = valid_values[(index + 1) % len(valid_values)]
    sub_or_user.__setattr__(option, new_value)

    await sub_or_user.save()
    return sub_or_user


async def set_sub_title(sub: db.Sub, title: Optional[str]) -> db.Sub:
    if sub.title == title:
        return sub
    sub.title = title
    await sub.save()
    logger.info(f"Subscription {sub.id} of {sub.user_id} title changed to {title}")
    return sub


async def del_subs_title(subs: Union[Iterable[db.Sub], db.Sub]) -> int:
    subs = [subs] if isinstance(subs, db.Sub) else list(subs)
    for sub in subs:
        sub.title = None
    return await db.Sub.bulk_update(subs, ["title"]) if subs else 0


async def set_sub_hashtags(
    sub: db.Sub, hashtags: Union[Iterable[str], str, None]
) -> db.Sub:
    if hashtags is None or isinstance(hashtags, str):
        new_hashtags = hashtags
    else:
        new_hashtags = " ".join(escape_hashtags(hashtags))
    if new_hashtags and len(new_hashtags) > 255:
        raise TooManyHashtagsError("Hashtags too long")
    elif not new_hashtags:
        new_hashtags = None
    if sub.tags != new_hashtags:
        sub.tags = new_hashtags
        await sub.save()
    return sub


async def set_sub_topic(sub: db.Sub, topic_id: Optional[int]) -> db.Sub:
    """
    Set the forum topic ID for a subscription.

    :param sub: The subscription to update
    :param topic_id: The forum topic ID, or None/0 to reset
    :return: The updated subscription
    """
    # Treat 0 as None (reset)
    if topic_id == 0:
        topic_id = None
    if sub.message_thread_id == topic_id:
        return sub
    sub.message_thread_id = topic_id
    await sub.save()
    logger.info(f"Subscription {sub.id} of {sub.user_id} topic changed to {topic_id}")
    return sub
