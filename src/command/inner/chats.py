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
Registry of connected chats and cache of forum topics, used by the button menu.

The registry (``ChatLink``) is for navigation only and never grants rights: every action is still checked by
``command_gatekeeper``. Must not import ``command.ui`` or ``command.utils`` at module level (import cycles).
"""

from __future__ import annotations

import asyncio
import re
from collections.abc import Iterable, Sequence
from typing import Optional, Union

from cachetools import TTLCache
from telethon.errors import RPCError
from telethon.tl import functions, types
from telethon.utils import get_peer_id

from ... import db, env, log
from ...i18n import i18n

logger = log.getLogger("RSStT.command")

ChatLink = db.models.ChatLink
ChatTopic = db.models.ChatTopic

KIND_CHANNEL, KIND_GROUP, KIND_FORUM = 0, 1, 2
STATUS_OK, STATUS_NO_RIGHTS, STATUS_LOST = 0, 1, 2
TOPIC_OPEN, TOPIC_CLOSED, TOPIC_DELETED = 0, 1, 2

TOPICS_PER_REQUEST = 20
INT32_MAX = 2**31 - 1

_TOPIC_ID_RE = re.compile(r"\d{1,10}", re.ASCII)
# t.me/c/<bare>/<topic>[/<message>] or t.me/<username>/<topic>[/<message>]
_TOPIC_LINK_RE = re.compile(
    r"(?:https?://)?(?:t\.me|telegram\.me|telegram\.dog)/"
    r"(?:c/(?P<bare>\d{1,16})|(?P<username>[a-z]\w{2,31}))"
    r"/(?P<tid>\d{1,10})(?:/\d{1,10})?/?(?P<query>[?#]\S*)?",
    re.ASCII | re.IGNORECASE,
)
# ?thread=<topic> (a message in a topic, older links) or ?comment=<id> (a comment, not a topic)
_TOPIC_QUERY_RE = re.compile(r"[?&#](?P<key>thread|comment)=(?P<id>\d{1,10})", re.ASCII)

_chats: TTLCache = TTLCache(maxsize=256, ttl=300)  # chat_id -> types.Channel
_touched: TTLCache = TTLCache(maxsize=4096, ttl=3600)  # (user_id, chat_id) -> True


class TopicInvalid(ValueError):
    """The forum topic does not exist (anymore) or cannot be checked."""


def thread_of(msg) -> Optional[int]:
    """The forum topic of a message; None for General, a non-forum chat or no message at all."""
    r = getattr(msg, "reply_to", None)
    if isinstance(r, types.MessageReplyHeader) and r.forum_topic:
        # a reply inside a topic carries the topic in reply_to_top_id, a plain message in reply_to_msg_id
        return r.reply_to_top_id or r.reply_to_msg_id
    return None


def parse_topic_ref(text: str) -> Optional[tuple[Union[int, str, None], int]]:
    """
    Parse a topic id or a link to a topic.

    :return: (bare chat id | username | None, topic id), None if not a topic reference
    """
    text = text.strip()
    if _TOPIC_ID_RE.fullmatch(text):
        chat, tid = None, int(text)
    elif m := _TOPIC_LINK_RE.fullmatch(text):
        chat, tid = int(m["bare"]) if m["bare"] else m["username"], int(m["tid"])
        if q := _TOPIC_QUERY_RE.search(m["query"] or ""):
            if q["key"] == "comment":
                return None
            tid = int(q["id"])
    else:
        return None
    return (chat, tid) if tid <= INT32_MAX else None


async def get_chat(chat_id: int) -> Optional[types.Channel]:
    """The channel or supergroup entity (cached for 5 minutes), None if it is not one or not accessible."""
    chat = _chats.get(chat_id)
    if chat is None:
        try:
            chat = await env.bot.get_entity(chat_id)
        except (ValueError, RPCError):
            return None
        if not isinstance(chat, types.Channel):
            return None
        _chats[chat_id] = chat
    return chat


def forget_chat(chat_id: int) -> None:
    _chats.pop(chat_id, None)


def kind_of(chat: types.Channel) -> int:
    if chat.broadcast:
        return KIND_CHANNEL
    return KIND_FORUM if chat.forum else KIND_GROUP


def can_post(chat: types.Channel) -> bool:
    """Whether the bot may post: in a channel only as the creator or an admin with post_messages."""
    if not chat.broadcast:
        return True
    return bool(chat.creator or (chat.admin_rights and chat.admin_rights.post_messages))


def can_manage_topics(chat: types.Channel) -> bool:
    return bool(chat.creator or (chat.admin_rights and chat.admin_rights.manage_topics))


async def _fetch_topics_chunk(chat_id: int, topic_ids: list[int]) -> dict[int, int]:
    """Ask Telegram about up to 20 topics and cache the answer. Raises RPCError or ValueError."""
    res = await env.bot(
        functions.messages.GetForumTopicsByIDRequest(peer=await env.bot.get_input_entity(chat_id), topics=topic_ids)
    )
    states = dict.fromkeys(topic_ids, TOPIC_DELETED)  # a topic missing from the answer is gone
    titles = {}
    for topic in res.topics:
        if isinstance(topic, types.ForumTopic):
            states[topic.id] = TOPIC_CLOSED if topic.closed else TOPIC_OPEN
            titles[topic.id] = topic.title
        else:  # ForumTopicDeleted
            states[topic.id] = TOPIC_DELETED
    for tid, state in states.items():
        await remember_topic(chat_id, tid, titles.get(tid), state)
    return states


async def fetch_topics(chat_id: int, topic_ids: Iterable[int]) -> dict[int, int]:
    """
    Fetch the titles and states of forum topics from Telegram and cache them (General is skipped).

    :return: {topic id: state} of the topics fetched, failures are only logged
    """
    ids = sorted({tid for tid in topic_ids if tid and tid > 1})
    states = {}
    for i in range(0, len(ids), TOPICS_PER_REQUEST):
        try:
            states.update(await _fetch_topics_chunk(chat_id, ids[i:i + TOPICS_PER_REQUEST]))
        except (ValueError, RPCError) as e:
            logger.warning(f"Failed to fetch the forum topics of {chat_id}: {e}")
            break  # the next chunks would fail the same way
    return states


async def validate_topic(chat_id: int, topic_id: int) -> int:
    """
    Check that a topic exists.

    :return: TOPIC_OPEN or TOPIC_CLOSED
    :raises TopicInvalid: the topic is deleted, unknown or cannot be checked
    """
    if topic_id <= 1:
        return TOPIC_OPEN  # General
    try:
        state = (await _fetch_topics_chunk(chat_id, [topic_id]))[topic_id]
    except (ValueError, RPCError) as e:  # not cached as deleted: the error may be temporary (e.g. flood)
        raise TopicInvalid(topic_id) from e
    if state == TOPIC_DELETED:
        raise TopicInvalid(topic_id)
    return state


async def remember_topic(
    chat_id: int, topic_id: int, title: Optional[str] = None, state: Optional[int] = None
) -> None:
    """Upsert a cached topic, fields passed as None are left untouched."""
    if not topic_id or topic_id <= 1:
        return  # General is never stored
    fields = {}
    if title:
        fields["title"] = title[:128]
    if state is not None:
        fields["state"] = state
    topic, created = await ChatTopic.get_or_create(
        defaults={"title": "", **fields}, chat_id=chat_id, topic_id=topic_id
    )
    if not created and fields:
        await topic.update_from_dict(fields).save()


async def known_topics(chat_id: int) -> list[ChatTopic]:
    """Topics to choose from: the cached open and closed ones plus every topic a feed or the default points to."""
    used = set(
        await db.Sub.filter(user_id=chat_id, message_thread_id__gt=1)
        .distinct()
        .values_list("message_thread_id", flat=True)
    )
    user = await db.User.get_or_none(id=chat_id)
    if user and user.default_message_thread_id and user.default_message_thread_id > 1:
        used.add(user.default_message_thread_id)
    topics = {t.topic_id: t for t in await ChatTopic.filter(chat_id=chat_id)}
    if missing := used - topics.keys():
        await fetch_topics(chat_id, missing)
        topics = {t.topic_id: t for t in await ChatTopic.filter(chat_id=chat_id)}
        # still unknown (fetch failed): keep them choosable under their id, not saved
        topics.update(
            (tid, ChatTopic(chat_id=chat_id, topic_id=tid, title="", state=TOPIC_OPEN))
            for tid in used - topics.keys()
        )
    return sorted(
        (t for t in topics.values() if t.state < TOPIC_DELETED or t.topic_id in used),
        key=lambda t: (t.title or str(t.topic_id)).casefold(),
    )


async def topic_label(chat_id: int, topic_id: Optional[int], lang: Optional[str] = None) -> Optional[str]:
    """Plain-text (not escaped) name of the topic of a sub or a default, None if the chat is not a forum."""
    if chat_id > 0:
        return None
    chat = await get_chat(chat_id)
    if chat is None or not chat.forum:
        return None
    if not topic_id or topic_id <= 1:
        return i18n[lang]["menu_topic_general"]
    topic = await ChatTopic.get_or_none(chat_id=chat_id, topic_id=topic_id)
    if topic is None:
        await fetch_topics(chat_id, (topic_id,))
        topic = await ChatTopic.get_or_none(chat_id=chat_id, topic_id=topic_id)
    name = topic.title if topic and topic.title else i18n[lang]["menu_topic_unknown"] % topic_id
    if topic and topic.state == TOPIC_DELETED:
        return f"{name} · {i18n[lang]['menu_topic_deleted']}"
    if topic and topic.state == TOPIC_CLOSED:
        return f"🔒 {name}"
    return name


def topic_button_text(t: ChatTopic) -> str:
    mark = {TOPIC_CLOSED: "🔒", TOPIC_DELETED: "🗑"}.get(t.state, "#")
    return f"{mark} {t.title or t.topic_id}"


async def create_topic(chat_id: int, title: str) -> int:
    """
    Create a forum topic and cache it.

    :return: the id of the new topic
    :raises RPCError: e.g. ChatAdminRequiredError or RightForbiddenError without the manage_topics right
    """
    title = title[:128]
    updates = await env.bot(
        functions.messages.CreateForumTopicRequest(peer=await env.bot.get_input_entity(chat_id), title=title)
    )
    updates = getattr(updates, "updates", ())
    tid = next(
        (
            u.message.id
            for u in updates
            if isinstance(u, types.UpdateNewChannelMessage)
            and isinstance(u.message, types.MessageService)
            and isinstance(u.message.action, types.MessageActionTopicCreate)
        ),
        None,
    ) or next((u.id for u in updates if isinstance(u, types.UpdateMessageID)), None)
    if tid is None:
        raise ValueError(f"No topic id in the reply to CreateForumTopicRequest for {chat_id}")
    await remember_topic(chat_id, tid, title, TOPIC_OPEN)
    return tid


async def link_chat(user_id: int, chat_id: int, title: str, kind: int, status: Optional[int] = None) -> None:
    """Upsert a registry row; status is left untouched when None (0 for a new row)."""
    defaults = {"title": (title or "")[:255], "kind": kind}
    if status is not None:
        defaults["status"] = status
    await ChatLink.update_or_create(defaults=defaults, user_id=user_id, chat_id=chat_id)


async def _link_quietly(user_id: int, chat_id: int, title: str, kind: int) -> None:
    try:
        await link_chat(user_id, chat_id, title, kind)
    except Exception as e:
        logger.warning(f"Failed to register chat {chat_id} for {user_id}", exc_info=e)


def touch_link(user_id: int, chat: types.Channel) -> None:
    """Register (in the background, at most once an hour) a chat that an admin has just managed the bot in."""
    chat_id = get_peer_id(chat)
    if (user_id, chat_id) in _touched:
        return
    _touched[(user_id, chat_id)] = True
    env.loop.create_task(_link_quietly(user_id, chat_id, chat.title, kind_of(chat)))


async def set_status(chat_id: int, status: int) -> int:
    """Set the status of all registry rows of a chat; returns the previous max status (STATUS_OK if none)."""
    prev = max(await ChatLink.filter(chat_id=chat_id).values_list("status", flat=True), default=STATUS_OK)
    await ChatLink.filter(chat_id=chat_id).update(status=status)
    return prev


async def unlink_chat(chat_id: int, user_id: Optional[int] = None) -> int:
    """Delete the registry rows of a chat (only the row of user_id if passed); returns the number deleted."""
    query = ChatLink.filter(chat_id=chat_id)
    if user_id is not None:
        query = query.filter(user_id=user_id)
    return await query.delete()


async def list_links(user_id: int, page: int, size: int = 8) -> tuple[list[ChatLink], int]:
    """:return: (links on the page, page count)"""
    query = ChatLink.filter(user_id=user_id)
    page_count = (await query.count() + size - 1) // size
    page = min(max(page, 1), max(page_count, 1))
    links = await query.order_by("status", "title", "id").offset((page - 1) * size).limit(size)
    return links, page_count


async def recent_links(user_id: int, limit: int = 4) -> list[ChatLink]:
    return await ChatLink.filter(user_id=user_id, status=STATUS_OK).order_by("-updated_at", "-id").limit(limit)


async def link_recipients(chat_id: int) -> list[int]:
    """Who to notify about a chat: the users who connected it, the managers if nobody did but it has subs."""
    users = list(await ChatLink.filter(chat_id=chat_id).values_list("user_id", flat=True))
    if not users and await db.Sub.filter(user_id=chat_id).exists():
        users = list(env.MANAGER)
    return users


async def backfill_links(user_id: int, limit: int = 100) -> int:
    """
    Register the chats with subs (made before the registry existed) where the user is an admin.

    :return: the number of chats registered
    """
    from ..utils import is_user_admin  # late import: command.utils imports this package

    # channels and supergroups only: the participants of an old-fashioned group cannot be checked
    chat_ids = await db.Sub.filter(user_id__lt=-(10**12)).distinct().limit(limit).values_list("user_id", flat=True)
    semaphore = asyncio.Semaphore(5)

    async def backfill(chat_id: int) -> bool:
        async with semaphore:
            try:
                if not (await is_user_admin(chat_id, user_id))[0]:
                    return False
            except RPCError:  # e.g. the bot is not in the chat anymore
                return False
            chat = await get_chat(chat_id)
            if chat is None:
                return False
            status = STATUS_OK if can_post(chat) else STATUS_NO_RIGHTS
            await link_chat(user_id, chat_id, chat.title, kind_of(chat), status)
            return True

    return sum(await asyncio.gather(*(backfill(chat_id) for chat_id in chat_ids)))


async def chat_known(chat_id: int) -> bool:
    return await ChatLink.filter(chat_id=chat_id).exists() or await db.Sub.filter(user_id=chat_id).exists()


async def apply_new_feed_topic(chat_id: int, sub_ids: Sequence[int], thread: Optional[int] = None) -> None:
    """
    Put new subs of a forum into a topic: where they were created, else the default topic of the chat.

    Subs whose topic is already set are left alone, General stays NULL.
    """
    if chat_id > 0 or not sub_ids:
        return
    if not thread or thread <= 1:
        user = await db.User.get_or_none(id=chat_id)
        thread = user.default_message_thread_id if user else None
    if thread and thread > 1:
        await db.Sub.filter(id__in=sub_ids, user_id=chat_id, message_thread_id__isnull=True).update(
            message_thread_id=thread
        )
