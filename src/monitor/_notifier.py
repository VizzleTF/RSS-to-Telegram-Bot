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

import asyncio
import json
import time
import zlib
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from itertools import islice
from traceback import format_exc
from typing import (
    Any,
    Awaitable,
    Callable,
    ClassVar,
    Final,
    Iterable,
    MutableMapping,
    Optional,
    Sequence,
    Union,
)

from telethon import hints
from telethon.errors import (
    BadRequestError,
    FloodWaitError,
    MessageIdInvalidError,
    ServerError,
    SlowModeWaitError,
    TimedOutError,
    TopicDeletedError,
)
from tortoise.expressions import Q
from tortoise.functions import Count

from .. import db, env, metrics, web
from ..command import inner
from ..command.utils import default_leave_chat_helper, escape_html
from ..compat import nullcontext
from ..db.models import Outbox
from ..errors_collection import EntityNotFoundError, UserBlockedErrors
from ..helpers.bg import bg
from ..helpers.pipeline import SameFuncPipelineContextManager, StopPipeline
from ..helpers.timeout import BatchTimeout
from ..i18n import i18n
from ..parsing.message import thread_reply_to
from ..parsing.post import Post, get_post_from_entry
from ._common import TIMEOUT, logger
from ._stat import NotifierStat

null_ctx_obj: Final[nullcontext] = nullcontext()

# Errors of the forum topic of a sub (not of the whole chat): resend to General instead of leaving the chat.
# TopicDeletedError and MessageIdInvalidError have the generic e.message 'BAD_REQUEST', hence the classes.
TOPIC_ERROR_MESSAGES: Final[frozenset[str]] = frozenset(
    {"TOPIC_CLOSED", "TOPIC_DELETED", "TOPIC_ID_INVALID", "MESSAGE_ID_INVALID", "REPLY_MESSAGE_ID_INVALID"}
)
TOPIC_ERROR_CLASSES: Final[tuple] = (TopicDeletedError, MessageIdInvalidError)
# Telegram or the network is unavailable for now: keep the outbox row and retry later.
RETRYABLE_ERRORS: Final[tuple] = (OSError, TimedOutError, ServerError, FloodWaitError, SlowModeWaitError)

# Fields of a feed entry that parse_entry() reads, the rest of the entry is not stored.
OUTBOX_ENTRY_KEYS: Final[tuple[str, ...]] = (
    "guid", "link", "title", "author", "summary", "content", "tags", "links", "media_content", "media_thumbnail",
    "itunes_duration",
)
# shortcut: larger entries (>~1 MiB of HTML) skip the outbox and are sent at most once, raise if feeds need it.
OUTBOX_MAX_ENTRY_SIZE: Final[int] = 256 * 1024  # compressed bytes
OUTBOX_MAX_ATTEMPTS: Final[int] = 10
OUTBOX_TTL: Final[timedelta] = timedelta(hours=24)
OUTBOX_BATCH: Final[int] = 200  # rows retried per periodic task
# Rows a sub may have at once: the posts of a feed that floods it (e.g. GUIDs changing on every fetch) are sent
# without retries beyond that, instead of filling the DB with copies of them.
OUTBOX_MAX_ROWS_PER_SUB: Final[int] = 100
# A claim is never held longer than a notifier task may run; an older one was lost and the row is retried.
OUTBOX_CLAIM_TTL: Final[float] = 2 * TIMEOUT

POSTS_SENT: Final[str] = "rsstt_posts_sent_total"
POSTS_FAILED: Final[str] = "rsstt_posts_failed_total"
TOPIC_FALLBACK: Final[str] = "rsstt_topic_fallback_total"
metrics.counter(POSTS_SENT, "Posts delivered to subscriptions")
metrics.counter(POSTS_FAILED, "Post deliveries that failed, by reason (retry means it will be retried)")
metrics.counter(TOPIC_FALLBACK, "Posts sent to General because the forum topic of the sub is closed or deleted")


async def _outbox_pending() -> float:
    try:
        return await Outbox.all().count()
    except Exception:  # DB not ready yet
        return float("nan")


metrics.gauge("rsstt_outbox_pending", "Post deliveries waiting in the outbox", _outbox_pending)


def topic_problem(e: BadRequestError) -> Optional[str]:
    """'closed' or 'deleted' if the error means that the forum topic cannot be posted to, None otherwise."""
    if e.message == "TOPIC_CLOSED":
        return "closed"
    if isinstance(e, TOPIC_ERROR_CLASSES) or e.message in TOPIC_ERROR_MESSAGES:
        return "deleted"
    return None


def pack_entry(entry: MutableMapping) -> Optional[bytes]:
    """Serialize what is needed to rebuild the post of an entry; None if it is too large for the outbox."""
    data = zlib.compress(
        json.dumps({k: entry[k] for k in OUTBOX_ENTRY_KEYS if k in entry}, default=str).encode()
    )
    return data if len(data) <= OUTBOX_MAX_ENTRY_SIZE else None


def unpack_entry(data: bytes) -> dict:
    return json.loads(zlib.decompress(data))


def outbox_backoff(attempts: int) -> timedelta:
    return timedelta(minutes=min(2**attempts, 120))


class Notifier:
    _stat: ClassVar[NotifierStat] = NotifierStat()

    # it may cause memory leak, but they are too small that leaking thousands of that is still not a big deal!
    _on_blocked_lock_bucket: ClassVar[dict[int, asyncio.Lock]] = defaultdict(
        asyncio.Lock
    )
    _user_blocked_counter: ClassVar[Counter] = Counter()
    # Outbox rows being delivered by this process (row id -> time.monotonic() of the claim).
    # The retry task skips them, so a post is never sent twice concurrently.
    _outbox_claims: ClassVar[dict[int, float]] = {}

    def __init__(
        self,
        feed: db.Feed,
        subs: Sequence[db.Sub],
        entries: Optional[Sequence[MutableMapping]] = None,
        reason: Optional[Union[web.WebError, str]] = None,
        on_blocked_cb: Callable[
            [hints.EntityLike], Awaitable[None]
        ] = default_leave_chat_helper,
        outbox: Optional[dict[tuple[int, int], Outbox]] = None,
    ):
        """
        :param outbox: claimed outbox rows by (sub id, entry index), settled after each delivery
        """
        if entries is not None and reason is not None:
            raise ValueError("entries and reason cannot be set at the same time")
        self._feed: Final[db.Feed] = feed
        self._subs: Final[set[db.Sub]] = set(subs)
        self._entries: Final[Optional[Sequence[MutableMapping]]] = entries
        self._reason: Final[Optional[Union[web.WebError, str]]] = reason
        self._on_blocked_cb: Callable[[hints.EntityLike], Awaitable[None]] = (
            on_blocked_cb
        )

        self._entry_count: Final[int] = len(entries) if entries is not None else 0
        self._sub_count: Final[int] = len(subs)
        self._cached_posts: dict[int, Union[Post, None, False]] = {}
        self._posts_got_counter: Final[Counter] = Counter()

        self._get_post_lock: Union[dict[int, asyncio.Lock], dict[int, nullcontext]] = (
            defaultdict(asyncio.Lock)
            if self._sub_count > 1
            # Reuse the same null ctx obj.
            else defaultdict(lambda: null_ctx_obj)
        )

        self._outbox: Final[dict[tuple[int, int], Outbox]] = outbox or {}

        self._raise_stop_pipeline_after_leave_chat: bool = False

    def _describe_subtask(self, sub: db.Sub, *_, **__) -> str:
        return f"{sub.id} (feed: {sub.feed_id}, user: {sub.user_id}): {self._feed.link}"

    def _on_subtask_notified(self, *_, **__):
        self._stat.notified()

    def _on_subtask_deactivated(self, *_, **__):
        self._stat.deactivated()

    def _on_subtask_canceled(self, err: BaseException, sub: db.Sub, *_, **__):
        self._stat.cancelled()
        logger.error(
            f"Notifier subtask failed due to CancelledError: {self._describe_subtask(sub)}",
            exc_info=err,
        )

    def _on_subtask_unknown_error(self, err: BaseException, sub: db.Sub, *_, **__):
        self._stat.unknown_error()
        logger.error(
            f"Notifier subtask failed due to an unknown error: {self._describe_subtask(sub)}",
            exc_info=err,
        )

    def _on_subtask_timeout(self, err: BaseException, sub: db.Sub, *_, **__):
        self._stat.timeout()
        logger.error(
            f"Notifier subtask timed out after {TIMEOUT}s: {self._describe_subtask(sub)}",
            exc_info=err,
        )

    def _on_subtask_timeout_unknown_error(
        self, err: BaseException, sub: db.Sub, *_, **__
    ):
        self._stat.timeout_unknown_error()
        logger.error(
            f"Notifier subtask timed out after {TIMEOUT}s and caused an unknown error: {self._describe_subtask(sub)}",
            exc_info=err,
        )

    def _on_notify_sub_with_entry_idx_finish(self, _any: Any, idx: int, *_, **__):
        self._posts_got_counter[idx] += 1
        if self._posts_got_counter[idx] >= self._sub_count and self._cached_posts.get(
            idx
        ):
            # Release references so that it can be garbage collected while some other posts are being notified.
            self._cached_posts[idx] = None

    def _on_notify_sub_with_entry_idx_error(
        self, err: BaseException, idx: int, sub: db.Sub, *_, **__
    ):
        post = self._cached_posts.get(idx)
        link = post and post.link
        logger.error(
            f"Error occurred while the notifier was sending {link} to sub {self._describe_subtask(sub)}",
            exc_info=err,
        )
        self._on_notify_sub_with_entry_idx_finish(_any=None, idx=idx)

    @classmethod
    def on_periodic_task(cls):
        cls._stat.print_summary()

    @classmethod
    async def enqueue(
        cls, subs: Sequence[db.Sub], entries: Sequence[MutableMapping]
    ) -> dict[tuple[int, int], Outbox]:
        """
        Write an outbox row for each (sub, entry) and claim it for the notifier about to send them.
        Call it in the transaction that saves the new entry hashes, so that an entry is never seen but not queued.
        """
        rows: dict[tuple[int, int], Outbox] = {}
        now = datetime.now(timezone.utc)
        try:
            queued = dict(
                await Outbox.filter(sub_id__in=[sub.id for sub in subs])
                .group_by("sub_id")
                .annotate(count=Count("id"))
                .values_list("sub_id", "count")
            )
            room = {sub.id: OUTBOX_MAX_ROWS_PER_SUB - queued.get(sub.id, 0) for sub in subs}
            if full := {sub_id: len(entries) - max(n, 0) for sub_id, n in room.items() if n < len(entries)}:
                logger.warning(
                    f"Outbox full for {len(full)} subs, their posts will be sent without retries "
                    f"(sub: posts): {dict(islice(full.items(), 20))}"
                )
            # entries beyond the room of every sub would get no row: do not even pack them
            for idx, entry in enumerate(entries[: max((0, *room.values()))]):
                if (payload := pack_entry(entry)) is None:
                    logger.warning(f"Entry too large for the outbox, it will not be retried: {entry.get('link')}")
                    continue
                for sub in subs:
                    if room[sub.id] <= idx:
                        continue
                    # The delivery about to start is attempt 1. Due at once, in case this process dies before it.
                    row = await Outbox.create(sub_id=sub.id, entry=payload, attempts=1, next_try_at=now)
                    cls._outbox_claims[row.id] = time.monotonic()
                    rows[sub.id, idx] = row
        except BaseException:
            cls.release(rows.values())
            raise
        return rows

    @classmethod
    def release(cls, rows: Iterable[Outbox]) -> None:
        """Let the retry task have these outbox rows (their delivery has ended or never started)."""
        for row in rows:
            cls._outbox_claims.pop(row.id, None)

    @classmethod
    async def retry_outbox(cls) -> None:
        """Resend outbox rows that are due and not being sent (left by a failure, a cancellation or a restart)."""
        mono = time.monotonic()
        for row_id, claimed_at in tuple(cls._outbox_claims.items()):
            if mono - claimed_at > OUTBOX_CLAIM_TTL:
                del cls._outbox_claims[row_id]  # the claim was lost, let the row be retried
        claimed = list(cls._outbox_claims)
        now = datetime.now(timezone.utc)

        # deactivated subs (deleted ones are gone by FK cascade) do not want their posts anymore
        if inactive := await Outbox.filter(sub__state=0).values_list("id", flat=True):
            await Outbox.filter(id__in=inactive).delete()
            logger.debug(f"Dropped {len(inactive)} outbox rows of deactivated subs")
        # Every await may let a notifier claim more rows: the queries skip the claims known before them,
        # the rows got are checked against the claims again right before taking them.
        if expired := [
            (row_id, sub_id)
            for row_id, sub_id in await Outbox.filter(
                Q(attempts__gte=OUTBOX_MAX_ATTEMPTS) | Q(created_at__lt=now - OUTBOX_TTL)
            ).exclude(id__in=claimed).values_list("id", "sub_id")
            if row_id not in cls._outbox_claims
        ]:
            await Outbox.filter(id__in=[row_id for row_id, _ in expired]).delete()
            metrics.inc(POSTS_FAILED, len(expired), reason="expired")
            logger.error(
                f"Gave up delivering {len(expired)} posts after {OUTBOX_MAX_ATTEMPTS} attempts or {OUTBOX_TTL} "
                f"(outbox row, sub): {expired[:20]}"
            )

        rows = (
            await Outbox.filter(next_try_at__lte=now, attempts__lt=OUTBOX_MAX_ATTEMPTS)
            .exclude(id__in=claimed)
            .order_by("id")
            .limit(OUTBOX_BATCH)
            .select_related("sub__feed", "sub__user")
        )
        by_sub: dict[int, list[Outbox]] = defaultdict(list)
        for row in rows:
            by_sub[row.sub_id].append(row)
        for sub_rows in by_sub.values():
            sub = sub_rows[0].sub
            entries: list[dict] = []
            outbox: dict[tuple[int, int], Outbox] = {}
            try:
                for row in sub_rows:
                    # No await between this check and the claim below, or the row could be sent twice concurrently.
                    if row.id in cls._outbox_claims:
                        continue  # in flight: enqueued by a monitor or claimed by an overlapping retry meanwhile
                    try:
                        entry = unpack_entry(row.entry)
                    except Exception as e:
                        logger.error(f"Dropped a corrupted outbox row {row.id} of sub {row.sub_id}", exc_info=e)
                        await Outbox.filter(id=row.id).delete()
                        continue
                    cls._outbox_claims[row.id] = mono
                    outbox[sub.id, len(entries)] = row
                    entries.append(entry)
                if entries:
                    # Count the attempt when it starts: a cancelled delivery (timeout, shutdown) backs off too.
                    for row in outbox.values():
                        row.attempts += 1
                        await Outbox.filter(id=row.id).update(
                            attempts=row.attempts, next_try_at=now + outbox_backoff(row.attempts)
                        )
                    logger.info(f"Retrying {len(entries)} undelivered posts of sub {sub.id}: {sub.feed.link}")
                    await cls(feed=sub.feed, subs=(sub,), entries=entries, outbox=outbox).notify_all()
            except BaseException:
                cls.release(outbox.values())  # not handed over to a notifier: due on the next run, not in 20 minutes
                raise

    async def _get_post(self, idx: int) -> Union[Post, None, False]:
        if (cached := self._cached_posts.get(idx)) is not None:
            return cached
        else:
            assert self._posts_got_counter[idx] == 0

        feed = self._feed
        entry = self._entries[idx]
        link = entry.get("link")
        try:
            post = await get_post_from_entry(entry, feed.title, feed.link)
        except Exception as e:
            logger.error(
                f"Failed to parse the post {link} (feed: {feed.link}) from entry:",
                exc_info=e,
            )
            try:
                error_message = Post(
                    f"Something went wrong while parsing the post {link} (feed: {feed.link}). "
                    f"Please check:<br><br>" + format_exc().replace("\n", "<br>"),
                    feed_title=feed.title,
                    link=link,
                )
                await error_message.send_formatted_post(
                    env.ERROR_LOGGING_CHAT, send_mode=2
                )
            except Exception as e:
                logger.error(
                    f"Failed to send parsing error message for {link} (feed: {feed.link}):",
                    exc_info=e,
                )
                await env.bot.send_message(
                    env.ERROR_LOGGING_CHAT,
                    "A parsing error message cannot be sent, please check the logs.",
                )
            self._cached_posts[idx] = False
            return False
        else:
            self._cached_posts[idx] = post
            return post

    async def _notify_sub_with_entry_idx(self, idx: int, sub: db.Sub) -> None:
        row = self._outbox.get((sub.id, idx))
        try:
            async with self._get_post_lock[idx]:
                post = await self._get_post(idx)
            # an unparsable entry has been reported already, retrying would not help
            outcome = await self._do_send(sub, post) if post else "parse"
        except asyncio.CancelledError as e:
            # Cancelled midway (timeout, shutdown): like a partial failure, never resend the parts already sent.
            if row and getattr(e, "sent_msgs", None):
                metrics.inc(POSTS_FAILED, reason="partial")
                await asyncio.shield(self._settle_outbox(row, settled=True))
            raise
        except Exception:
            metrics.inc(POSTS_FAILED, reason="retry")
            if row:
                await self._settle_outbox(row, settled=False)
            raise
        if outcome == "sent":
            metrics.inc(POSTS_SENT)
        else:
            metrics.inc(POSTS_FAILED, reason=outcome)
            if outcome == "blocked":
                logger.warning(f"Dropped {post.link} for sub {self._describe_subtask(sub)}: the chat is unavailable")
        if row:
            await self._settle_outbox(row, settled=outcome != "retry")

    async def _settle_outbox(self, row: Outbox, settled: bool) -> None:
        # A crash (or a cancellation) between the send and this point resends the post later, and so does a lost
        # reply to a sent message: the sources of duplicates, since partially sent posts are settled, not retried.
        if settled:
            await Outbox.filter(id=row.id).delete()
            return
        # the attempt is counted already (enqueue() or retry_outbox()), back off from its failure
        await Outbox.filter(id=row.id).update(
            next_try_at=datetime.now(timezone.utc) + outbox_backoff(row.attempts)
        )

    async def _notify_sub(self, sub: db.Sub) -> None:
        try:
            async with SameFuncPipelineContextManager[[int, db.Sub], None](
                func=self._notify_sub_with_entry_idx,
                on_success=self._on_notify_sub_with_entry_idx_finish,
                on_error=self._on_notify_sub_with_entry_idx_error,
            ) as _notify_sub_with_entry_idx:
                for idx in range(self._entry_count):
                    _notify_sub_with_entry_idx(idx, sub)
        finally:
            # Unsettled rows (cancelled, chat left) are up to the retry task now.
            self.release(
                row for idx in range(self._entry_count) if (row := self._outbox.get((sub.id, idx)))
            )
        # Release references so that it can be garbage collected while some other subs are being notified.
        self._subs.discard(sub)

    async def _notify_all(self) -> None:
        subs = self._subs

        if not subs:
            return

        self._raise_stop_pipeline_after_leave_chat = True

        _notify_sub: BatchTimeout[[db.Sub], None]
        async with BatchTimeout[[db.Sub], None](
            func=self._notify_sub,
            timeout=TIMEOUT,
            loop=env.loop,
            on_success=self._on_subtask_notified,
            on_canceled=self._on_subtask_canceled,
            on_error=self._on_subtask_unknown_error,
            on_timeout=self._on_subtask_timeout,
            on_timeout_error=self._on_subtask_timeout_unknown_error,
        ) as _notify_sub:
            for sub in subs:
                _notify_sub(sub)
            del sub

        logger.debug(
            f"Notified {self._sub_count} subs: {self._feed.id}: {self._feed.link}"
        )

    async def _deactivate_feed_and_notify_all(self) -> None:
        feed = self._feed
        subs = self._subs
        reason = self._reason

        await inner.utils.deactivate_feed(feed)

        if not subs:  # nobody has subbed it or no active sub exists
            return

        user_id_lang_map: dict[int, str] = dict(
            await db.User.filter(id__in={sub.user_id for sub in subs}).values_list(
                "id", "lang"
            )
        )
        lang_msg_body_map: dict[str, str] = {
            lang: "\n".join(
                (
                    i18n[lang]["feed_deactivated_warn"],
                    (
                        (
                            reason.i18n_message(lang)
                            if isinstance(reason, web.WebError)
                            else reason
                        )
                        if reason
                        else ""
                    ),
                )
            )
            for lang in user_id_lang_map.values()
        }

        sub_count = len(subs)
        feed_description = f"{feed.id}: {feed.link}"
        del reason

        _do_send: BatchTimeout[[db.Sub, str], None]
        async with BatchTimeout[[db.Sub, str], None](
            func=self._do_send,
            timeout=TIMEOUT,
            loop=env.loop,
            on_success=self._on_subtask_deactivated,
            on_canceled=self._on_subtask_canceled,
            on_error=self._on_subtask_unknown_error,
            on_timeout=self._on_subtask_timeout,
            on_timeout_error=self._on_subtask_timeout_unknown_error,
        ) as _do_send:
            for sub in subs:
                _do_send(
                    sub=sub,
                    post=(
                        f'<a href="{feed.link}">{escape_html(sub.title or feed.title)}</a>\n'
                        + lang_msg_body_map[user_id_lang_map[sub.user_id]]
                    ),
                )
            del sub, subs, feed, user_id_lang_map, lang_msg_body_map

        logger.debug(f"Deactivated {sub_count} subs: {feed_description}")

    async def _do_send(self, sub: db.Sub, post: Union[str, Post]) -> str:
        self._stat.start()
        try:
            return await self._send(sub, post)
        finally:
            self._stat.finish()

    @staticmethod
    async def _send_to(sub: db.Sub, post: Union[str, Post], to_general: bool) -> None:
        if isinstance(post, str):
            await env.bot.send_message(
                sub.user_id,
                post,
                parse_mode="html",
                silent=not sub.notify,
                reply_to=None if to_general else thread_reply_to(sub.message_thread_id),
            )
        else:
            await post.send_formatted_post_according_to_sub(sub, to_general=to_general)

    async def _send(self, sub: db.Sub, post: Union[str, Post]) -> str:
        """
        Send a post (or an HTML message) to a sub.

        :return: "sent", "retry" (keep the outbox row) or why the delivery failed for good
        """
        user_id = sub.user_id
        try:
            try:
                try:
                    await env.bot.get_input_entity(
                        user_id
                    )  # verify that the input entity can be gotten first
                except (
                    ValueError
                ):  # cannot get the input entity, the user may have banned the bot
                    return await self._on_blocked(
                        user_id=user_id,
                        err_msg=EntityNotFoundError.__name__,
                    )
                try:
                    await self._send_to(sub, post, to_general=False)
                except BadRequestError as e:
                    if not (thread_reply_to(sub.message_thread_id) and (problem := topic_problem(e))):
                        raise
                    # a topic error is not a chat error: never count it towards leaving the chat
                    if not await self._on_topic_problem(sub, post, e, problem):
                        return "topic"
                if self._user_blocked_counter[user_id]:  # reset the counter if success
                    del self._user_blocked_counter[user_id]
                return "sent"
            except UserBlockedErrors as e:
                return await self._on_blocked(user_id=user_id, err_msg=type(e).__name__)
            except BadRequestError as e:
                logger.warning(
                    f"Bad request while sending to sub {self._describe_subtask(sub)}: {e}"
                )
                raise
        except RETRYABLE_ERRORS as e:
            if getattr(e, "sent_msgs", None):
                logger.warning(
                    f"Failed to send the rest of a post to sub {self._describe_subtask(sub)}, "
                    f"not retrying to avoid duplicating its first parts: {e!r}"
                )
                return "partial"
            logger.warning(
                f"Failed to send to sub {self._describe_subtask(sub)}, will retry: {e!r}"
            )
            return "retry"
        except Exception as e:
            outcome = "bad_request" if isinstance(e, BadRequestError) else "error"
            link = getattr(post, "link", None)
            feed_link = getattr(post, "feed_link", None) or self._feed.link
            logger.error(
                f"Failed to send {link} (feed: {feed_link}, user: {sub.user_id}):",
                exc_info=e,
            )
            if isinstance(post, str):
                return outcome  # a service message, the log is enough
            try:
                error_message = Post(
                    f"Something went wrong while sending this post (feed: {feed_link}, user: {sub.user_id}). "
                    "Please check:<br><br>" + format_exc().replace("\n", "<br>"),
                    title=post.title,
                    feed_title=post.feed_title,
                    link=link,
                    author=post.author,
                    feed_link=feed_link,
                )
                await error_message.send_formatted_post(
                    env.ERROR_LOGGING_CHAT, send_mode=2
                )
            except Exception as e:
                logger.error(
                    f"Failed to send sending error message for {link} "
                    f"(feed: {feed_link}, user: {sub.user_id}):",
                    exc_info=e,
                )
                await env.bot.send_message(
                    env.ERROR_LOGGING_CHAT,
                    "An sending error message cannot be sent, please check the logs.",
                )
            return outcome

    async def _on_topic_problem(
        self, sub: db.Sub, post: Union[str, Post], e: BadRequestError, problem: str
    ) -> bool:
        """
        The forum topic of the sub is closed or deleted: send the post to General instead.

        :return: whether the post was sent to General
        """
        try:
            if getattr(e, "sent_msgs", None):
                logger.warning(
                    f"Forum topic {sub.message_thread_id} is {problem} ({e}), part of the post is already there, "
                    f"not resending it to General to avoid duplicates: {self._describe_subtask(sub)}"
                )
                return False
            logger.warning(
                f"Forum topic {sub.message_thread_id} is {problem} ({e}), sending to General: "
                f"{self._describe_subtask(sub)}"
            )
            metrics.inc(TOPIC_FALLBACK)
            await self._send_to(sub, post, to_general=True)  # still the same delivery attempt
            return True
        finally:
            await self._call_topic_problem_hook(sub, problem)

    async def _call_topic_problem_hook(self, sub: db.Sub, problem: str) -> None:
        try:
            from ..command import menu_chats

            notify_topic_problem = menu_chats.notify_topic_problem
        except (ImportError, AttributeError) as e:  # the chats menu is not there yet
            logger.debug(f"Topic problem hook unavailable: {e}")
            return
        try:
            await notify_topic_problem(sub.user_id, sub.id, sub.message_thread_id, problem)
        except Exception as e:
            logger.error(f"Topic problem hook failed: {self._describe_subtask(sub)}", exc_info=e)

    async def _on_blocked(self, user_id: int, err_msg: str) -> str:
        """
        :return: the outcome of the delivery: "retry" while the chat may be back soon (e.g. the posting right is
            revoked for a while), "blocked" once it is given up
        """
        on_blocked_lock = self._on_blocked_lock_bucket[user_id]
        if on_blocked_lock.locked():
            return "retry"  # no need to unsub twice!
        async with on_blocked_lock:
            if self._user_blocked_counter[user_id] < 5:
                self._user_blocked_counter[user_id] += 1
                return "retry"  # skip once
            # fail for 5 times, consider been banned
            del self._user_blocked_counter[user_id]
            logger.error(f"User blocked ({err_msg}): {user_id}")
            await self._on_blocked_cb(user_id)
            if self._raise_stop_pipeline_after_leave_chat:
                raise StopPipeline()
            return "blocked"

    @bg
    async def notify_all(self) -> None:
        return (
            await self._notify_all()
            if self._reason is None
            else await self._deactivate_feed_and_notify_all()
        )
