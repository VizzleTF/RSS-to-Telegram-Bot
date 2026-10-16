"""Forum topic errors in the notifier: fallback to General, the topic hook, no chat-level side effects."""

import asyncio
import types as pytypes

import pytest
from telethon.errors import (
    BadRequestError,
    FloodWaitError,
    MessageIdInvalidError,
    TopicDeletedError,
    UserIsBlockedError,
)
from telethon.tl import types

from src import command, env, locks, metrics
from src.monitor import _notifier
from src.monitor._notifier import Notifier
from src.parsing import message
from src.parsing.medium import MEDIA_GROUP


class Obj:
    """Hashable attribute bag (Notifier keeps subs in a set)."""

    def __init__(self, **kw):
        self.__dict__.update(kw)


class FakeBot:
    def __init__(self, send_errors=()):
        self.sent = []
        self.send_errors = list(send_errors)

    async def get_input_entity(self, peer):
        return peer

    async def send_message(self, entity, message, **kw):
        self.sent.append((entity, message, kw))
        if self.send_errors:
            raise self.send_errors.pop(0)

    def is_connected(self):
        return True


class FakePost:
    """Raises the scripted errors in order, then succeeds; records to_general of every attempt."""

    link = 'https://example.com/post'
    feed_link = 'https://example.com/feed.xml'
    title = feed_title = author = None

    def __init__(self, *errors):
        self.errors = list(errors)
        self.calls = []

    async def send_formatted_post_according_to_sub(self, sub, to_general=False):
        self.calls.append(to_general)
        if self.errors:
            raise self.errors.pop(0)


@pytest.fixture
def notifier(monkeypatch):
    monkeypatch.setattr(env, 'bot', FakeBot())
    hook_calls, blocked_calls, reports = [], [], []

    async def notify_topic_problem(*args):
        hook_calls.append(args)

    async def on_blocked(self, user_id, err_msg):
        blocked_calls.append((user_id, err_msg))
        return 'blocked'  # as if the chat was given up

    class Report:
        def __init__(self, html, **kw):
            reports.append(html)

        async def send_formatted_post(self, *_, **__):
            pass

    monkeypatch.setattr(command, 'menu_chats', pytypes.SimpleNamespace(notify_topic_problem=notify_topic_problem),
                        raising=False)
    monkeypatch.setattr(Notifier, '_on_blocked', on_blocked)
    monkeypatch.setattr(_notifier, 'Post', Report)
    sub = Obj(id=7, user_id=-1001, feed_id=3, message_thread_id=42, notify=1)
    n = Notifier(feed=Obj(id=3, link='https://example.com/feed.xml', title='feed'), subs=[sub])
    return pytypes.SimpleNamespace(n=n, sub=sub, hook=hook_calls, blocked=blocked_calls, reports=reports)


def _value(name, **kw):
    return metrics._values[name].get(metrics.labels(**kw), 0)


@pytest.mark.parametrize('error, problem', [
    (BadRequestError(None, 'TOPIC_CLOSED'), 'closed'),
    (TopicDeletedError(None), 'deleted'),  # e.message is the generic 'BAD_REQUEST'
    (MessageIdInvalidError(None), 'deleted'),
    (BadRequestError(None, 'TOPIC_ID_INVALID'), 'deleted'),
    (BadRequestError(None, 'REPLY_MESSAGE_ID_INVALID'), 'deleted'),
])
async def test_topic_error_falls_back_to_general(notifier, error, problem):
    fallbacks = _value(_notifier.TOPIC_FALLBACK)
    post = FakePost(error)
    assert await notifier.n._send(notifier.sub, post) == 'sent'
    assert post.calls == [False, True]
    assert notifier.hook == [(-1001, 7, 42, problem)]
    assert notifier.blocked == [] and notifier.reports == []
    assert _value(_notifier.TOPIC_FALLBACK) == fallbacks + 1


async def test_partially_sent_post_is_not_resent(notifier):
    error = TopicDeletedError(None)
    error.sent_msgs = [object()]  # set by MessageDispatcher: the first part is already in the topic
    post = FakePost(error)
    assert await notifier.n._send(notifier.sub, post) == 'topic'
    assert post.calls == [False]
    assert notifier.hook == [(-1001, 7, 42, 'deleted')]
    assert notifier.blocked == []


async def test_fallback_failure_still_calls_hook(notifier):
    post = FakePost(BadRequestError(None, 'TOPIC_CLOSED'), UserIsBlockedError(None))
    assert await notifier.n._send(notifier.sub, post) == 'blocked'
    assert post.calls == [False, True]
    assert notifier.hook == [(-1001, 7, 42, 'closed')]
    assert notifier.blocked == [(-1001, 'UserIsBlockedError')]  # chat-level error of the General send


async def test_missing_hook_is_ignored(notifier, monkeypatch):
    monkeypatch.delattr(command, 'menu_chats')
    post = FakePost(BadRequestError(None, 'TOPIC_CLOSED'))
    assert await notifier.n._send(notifier.sub, post) == 'sent'
    assert post.calls == [False, True]


async def test_closed_general_is_not_a_topic_error(notifier):
    notifier.sub.message_thread_id = None
    post = FakePost(BadRequestError(None, 'TOPIC_CLOSED'))
    assert await notifier.n._send(notifier.sub, post) == 'bad_request'
    assert post.calls == [False] and notifier.hook == [] and notifier.blocked == []
    assert len(notifier.reports) == 1  # reported to ERROR_LOGGING_CHAT


async def test_other_bad_request_is_logged_and_reported(notifier, caplog):
    post = FakePost(BadRequestError(None, 'MESSAGE_TOO_LONG'))
    assert await notifier.n._send(notifier.sub, post) == 'bad_request'
    assert post.calls == [False] and notifier.hook == [] and notifier.blocked == []
    assert len(notifier.reports) == 1
    assert any('Bad request while sending to sub 7' in r.getMessage() for r in caplog.records)


async def test_failed_error_report_falls_back_to_text(notifier, monkeypatch):
    class BrokenReport:
        def __init__(self, *_, **__):
            raise RuntimeError('cannot build the report')

    monkeypatch.setattr(_notifier, 'Post', BrokenReport)
    post = FakePost(BadRequestError(None, 'MESSAGE_TOO_LONG'))
    assert await notifier.n._send(notifier.sub, post) == 'bad_request'
    assert env.bot.sent[0][0] == env.ERROR_LOGGING_CHAT


async def test_user_blocked_is_a_chat_error(notifier):
    post = FakePost(UserIsBlockedError(None))
    assert await notifier.n._send(notifier.sub, post) == 'blocked'
    assert notifier.blocked == [(-1001, 'UserIsBlockedError')] and notifier.hook == []


async def test_network_error_is_retried(notifier):
    post = FakePost(ConnectionError('Cannot send requests while disconnected'))
    assert await notifier.n._send(notifier.sub, post) == 'retry'
    assert notifier.reports == []


async def test_partially_sent_post_is_not_retried(notifier):
    error = ConnectionError('Connection reset')
    error.sent_msgs = [object()]
    assert await notifier.n._send(notifier.sub, FakePost(error)) == 'partial'


async def test_failing_service_message_does_not_crash(notifier):
    env.bot.send_errors = [RuntimeError('boom')]
    assert await notifier.n._send(notifier.sub, 'feed deactivated') == 'error'  # no AttributeError on post.link


async def test_service_message_topic_fallback(notifier):
    env.bot.send_errors = [TopicDeletedError(None)]
    assert await notifier.n._send(notifier.sub, 'feed deactivated') == 'sent'
    assert [kw['reply_to'] for *_, kw in env.bot.sent] == [42, None]


@pytest.mark.parametrize('thread_id', [None, 0, 1, -5])
async def test_general_is_never_a_reply_to(notifier, thread_id):
    notifier.sub.message_thread_id = thread_id
    assert await notifier.n._send(notifier.sub, 'hello') == 'sent'
    assert env.bot.sent[0][2]['reply_to'] is None
    assert message.MessageDispatcher(user_id=1, html='x', message_thread_id=thread_id).message_thread_id is None


class FakeMessage:
    def __init__(self, error=None):
        self.error = error
        self.calls = []

    async def send(self, reply_to=None, top_msg_id=None):
        self.calls.append((reply_to, top_msg_id))
        if self.error:
            raise self.error
        return Obj(id=100 + len(self.calls))


def test_dispatcher_marks_sent_parts(run):
    first, second = FakeMessage(), FakeMessage(TopicDeletedError(None))
    dispatcher = message.MessageDispatcher(user_id=-1001, html='x', message_thread_id=42)
    dispatcher.messages = [first, second]
    with pytest.raises(TopicDeletedError) as e:
        run(dispatcher.send_messages())
    assert first.calls == [(42, 42)]
    assert second.calls[0][1] == 42 and second.calls[0][0].id == 101  # replies to the first part, in topic 42
    assert len(e.value.sent_msgs) == 1

    dispatcher.messages = [FakeMessage(TopicDeletedError(None))]
    with pytest.raises(TopicDeletedError) as e:
        run(dispatcher.send_messages())
    assert e.value.sent_msgs == []  # nothing sent: the notifier may resend to General


def test_album_reply_to_sets_top_msg_id(run, monkeypatch):
    requests = []

    class AlbumBot:
        async def _file_to_media(self, medium):
            return None, medium, None

        async def get_input_entity(self, peer):
            return types.InputPeerChannel(1, 2)

        async def __call__(self, request):
            requests.append(request)

        def _get_response_message(self, *_):
            return []

    monkeypatch.setattr(env, 'bot', AlbumBot())
    album = message.Message(-1001, 'caption', None, [types.InputMediaEmpty(), types.InputMediaEmpty()], MEDIA_GROUP)
    run(album.send(reply_to=42, top_msg_id=42))  # first message of a post: reply to the topic itself
    run(album.send(reply_to=types.Message(101, None, None, ''), top_msg_id=42))  # later parts: inside the topic
    run(album.send(reply_to=None, top_msg_id=None))  # General
    assert [(r.reply_to.reply_to_msg_id, r.reply_to.top_msg_id) for r in requests[:2]] == [(42, None), (101, 42)]
    assert requests[2].reply_to is None


def test_flood_dropped_first_part_fails_the_post(run):
    dispatcher = message.MessageDispatcher(user_id=-1001, html='x')
    dispatcher.messages = [FakeMessage(FloodWaitError(None, capture=5)), FakeMessage()]
    with pytest.raises(FloodWaitError) as e:
        run(dispatcher.send_messages())
    assert e.value.sent_msgs == []  # the notifier keeps the outbox row and retries the whole post

    first, dropped, last = FakeMessage(), FakeMessage(FloodWaitError(None, capture=5)), FakeMessage()
    dispatcher.messages = [first, dropped, last]
    run(dispatcher.send_messages())  # a later part is dropped as before, the rest still goes
    assert last.calls[0][0].id == 101  # replies to the first part


async def test_flood_wait_without_sent_parts_is_retried(notifier):
    error = FloodWaitError(None, capture=5)
    error.sent_msgs = []
    assert await notifier.n._send(notifier.sub, FakePost(error)) == 'retry'


def test_message_raises_after_flood_retries(run, monkeypatch):
    calls = []

    class FloodBot:
        async def send_message(self, **kw):
            calls.append(kw)
            raise FloodWaitError(None, capture=0)

    async def no_wait(*_, **__):
        pass

    monkeypatch.setattr(env, 'bot', FloodBot())
    monkeypatch.setattr(locks, 'user_flood_wait_background', no_wait)
    with pytest.raises(FloodWaitError):
        run(message.Message(-1001, 'text').send())
    assert len(calls) == 2  # telethon retries each call too: max_tries == 2 * 2


async def test_blocked_chat_is_retried_until_given_up(monkeypatch):
    """A revoked posting right may come back: the post is retried until the chat is given up for good."""
    monkeypatch.setattr(env, 'bot', FakeBot())
    monkeypatch.setattr(Notifier, '_user_blocked_counter', _notifier.Counter())
    given_up = []

    async def leave(user_id):
        given_up.append(user_id)

    sub = Obj(id=8, user_id=-1002, feed_id=3, message_thread_id=None, notify=1)
    n = Notifier(feed=Obj(id=3, link='https://example.com/feed.xml', title='feed'), subs=[sub], on_blocked_cb=leave)
    outcomes = [await n._send(sub, FakePost(UserIsBlockedError(None))) for _ in range(6)]
    assert outcomes == ['retry'] * 5 + ['blocked'] and given_up == [-1002]


def test_dispatcher_marks_sent_parts_on_cancel(run):
    class SlowMessage(FakeMessage):
        async def send(self, reply_to=None, top_msg_id=None):
            await asyncio.sleep(3600)  # e.g. waiting for the flood lock when the shutdown comes

    dispatcher = message.MessageDispatcher(user_id=-1003, html='x')
    dispatcher.messages = [FakeMessage(), SlowMessage()]

    async def cancel_midway():
        task = asyncio.ensure_future(dispatcher.send_messages())
        await asyncio.sleep(0.05)
        task.cancel()
        with pytest.raises(asyncio.CancelledError) as e:
            await task
        return e.value

    assert len(run(cancel_midway()).sent_msgs) == 1  # the notifier settles the post instead of resending it all
