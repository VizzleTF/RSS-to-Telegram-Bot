"""Chat registry and forum topic cache of the button menu (src/command/inner/chats.py) and the menu options."""

import asyncio
import contextvars
from types import SimpleNamespace

import pytest
from telethon.errors import RPCError
from telethon.tl import functions, types

from src import db, env
from src.command.inner import chats

CHAT = -1007770000001  # ids unique to this module: the test SQLite DB is shared
OTHER = -1007770000002


@pytest.fixture(scope='module')
def database(run):
    try:
        run(db.init())
        yield
    finally:
        run(db.close())


def in_fresh_task(run, aw):
    """Run in a task that did not inherit db.init()'s contextvars, like monitor jobs and event handlers."""
    async def wrapper():
        return await aw

    return run(env.loop.create_task(wrapper(), context=contextvars.Context()))


def channel(broadcast=False, forum=False, creator=False, **rights):
    return types.Channel(id=7770000001, title='Chat', photo=types.ChatPhotoEmpty(), date=None, broadcast=broadcast,
                         megagroup=not broadcast, forum=forum, creator=creator,
                         admin_rights=types.ChatAdminRights(**rights) if rights else None)


def forum_topic(tid, title, closed=False):
    return types.ForumTopic(id=tid, date=None, peer=types.PeerChannel(7770000001), title=title, icon_color=0,
                            top_message=tid, read_inbox_max_id=0, read_outbox_max_id=0, unread_count=0,
                            unread_mentions_count=0, unread_reactions_count=0, unread_poll_votes_count=0,
                            from_id=types.PeerUser(1), notify_settings=types.PeerNotifySettings(), closed=closed)


class FakeBot:
    """Answers GetForumTopicsByIDRequest from `topics` (ids not in it are left out) or raises `error`."""

    def __init__(self, topics=(), error=None, entity=None, updates=None):
        self.topics = {t.id: t for t in topics}
        self.error = error
        self.entity = entity
        self.updates = updates
        self.requests = []

    async def get_input_entity(self, _peer):
        return types.InputPeerChannel(7770000001, 0)

    async def get_entity(self, _peer):
        if self.entity is None:
            raise ValueError('unknown entity')
        return self.entity

    async def __call__(self, request):
        self.requests.append(request)
        if self.error:
            raise self.error
        if isinstance(request, functions.messages.GetForumTopicsByIDRequest):
            return SimpleNamespace(topics=[self.topics[i] for i in request.topics if i in self.topics])
        return self.updates


@pytest.fixture
def bot(monkeypatch):
    def install(**kwargs):
        fake = FakeBot(**kwargs)
        monkeypatch.setattr(env, 'bot', fake)
        chats._chats.clear()
        return fake

    return install


def reply_header(**kwargs):
    return SimpleNamespace(reply_to=types.MessageReplyHeader(**kwargs))


@pytest.mark.parametrize('msg, expected', [
    (None, None),
    (SimpleNamespace(reply_to=None), None),
    (reply_header(reply_to_msg_id=10), None),  # a reply in a non-forum chat
    (reply_header(forum_topic=False, reply_to_msg_id=10, reply_to_top_id=5), None),
    (reply_header(forum_topic=True, reply_to_msg_id=45), 45),  # a message in topic 45
    (reply_header(forum_topic=True, reply_to_msg_id=1050, reply_to_top_id=45), 45),  # a reply inside topic 45
])
def test_thread_of(msg, expected):
    assert chats.thread_of(msg) == expected


@pytest.mark.parametrize('text, expected', [
    ('https://t.me/c/123/45', (123, 45)),
    ('t.me/c/123/45/1050', (123, 45)),
    ('  https://t.me/c/1234567890/45/1050?single  ', (1234567890, 45)),
    ('https://t.me/grp/45', ('grp', 45)),
    ('https://telegram.me/My_Group/45/7', ('My_Group', 45)),
    ('https://t.me/c/123/1050?thread=45', (123, 45)),  # a message in a topic, the older link
    ('https://t.me/grp/1050?comment=7', None),  # a comment under a channel post
    ('45', (None, 45)),
    ('0', (None, 0)),
    ('1', (None, 1)),
    ('t.me/c/123', None),  # a chat, not a topic
    ('https://t.me/c/123/abc', None),
    ('https://example.com/c/123/45', None),
    ('99999999999', None),  # beyond int32
    ('-5', None),
    ('٤٥', None),  # non-ASCII digits
    ('topic 45', None),
    ('', None),
])
def test_parse_topic_ref(text, expected):
    assert chats.parse_topic_ref(text) == expected


def test_chat_kind_and_rights():
    assert chats.kind_of(channel(broadcast=True)) == chats.KIND_CHANNEL
    assert chats.kind_of(channel()) == chats.KIND_GROUP
    assert chats.kind_of(channel(forum=True)) == chats.KIND_FORUM

    assert chats.can_post(channel(broadcast=True, creator=True))
    assert chats.can_post(channel(broadcast=True, post_messages=True))
    assert not chats.can_post(channel(broadcast=True, edit_messages=True))
    assert not chats.can_post(channel(broadcast=True))
    assert chats.can_post(channel())  # in a group any member may post

    assert chats.can_manage_topics(channel(forum=True, creator=True))
    assert chats.can_manage_topics(channel(forum=True, manage_topics=True))
    assert not chats.can_manage_topics(channel(forum=True, delete_messages=True))
    assert not chats.can_manage_topics(channel(forum=True))


def test_topic_button_text():
    assert chats.topic_button_text(db.models.ChatTopic(topic_id=5, title='News', state=0)) == '# News'
    assert chats.topic_button_text(db.models.ChatTopic(topic_id=5, title='News', state=1)) == '🔒 News'
    assert chats.topic_button_text(db.models.ChatTopic(topic_id=5, title='', state=2)) == '🗑 5'


def test_chat_links(run, database):
    async def check():
        await chats.link_chat(1, CHAT, 'Old', chats.KIND_GROUP)
        await chats.link_chat(1, CHAT, 'New', chats.KIND_FORUM)  # idempotent: an update, not a second row
        await chats.link_chat(2, CHAT, 'New', chats.KIND_FORUM, chats.STATUS_NO_RIGHTS)
        rows = await db.models.ChatLink.filter(chat_id=CHAT).order_by('user_id')
        first = [(r.user_id, r.title, r.kind, r.status) for r in rows]

        prev_max = await chats.set_status(CHAT, chats.STATUS_LOST)
        prev_lost = await chats.set_status(CHAT, chats.STATUS_OK)
        prev_none = await chats.set_status(OTHER, chats.STATUS_LOST)  # no rows: like a chat that was fine
        await chats.link_chat(1, CHAT, 'New', chats.KIND_FORUM)  # status=None leaves it alone
        statuses = await db.models.ChatLink.filter(chat_id=CHAT).values_list('status', flat=True)

        recipients = sorted(await chats.link_recipients(CHAT))
        nobody = await chats.link_recipients(OTHER)
        known = await chats.chat_known(CHAT), await chats.chat_known(OTHER)

        await chats.set_status(CHAT, chats.STATUS_NO_RIGHTS)
        await db.models.ChatLink.filter(chat_id=CHAT, user_id=2).update(status=chats.STATUS_OK)
        recent = [link.chat_id for link in await chats.recent_links(2)]
        no_recent = await chats.recent_links(1)  # its only link is not ok

        mine = await chats.unlink_chat(CHAT, user_id=1)  # only the row of user 1
        left = await db.models.ChatLink.filter(chat_id=CHAT).values_list('user_id', flat=True)
        rest = await chats.unlink_chat(CHAT)
        return first, (prev_max, prev_lost, prev_none), list(statuses), recipients, nobody, known, recent, \
            no_recent, mine, list(left), rest

    first, prevs, statuses, recipients, nobody, known, recent, no_recent, mine, left, rest = in_fresh_task(run, check())
    assert first == [(1, 'New', chats.KIND_FORUM, chats.STATUS_OK), (2, 'New', chats.KIND_FORUM, chats.STATUS_NO_RIGHTS)]
    assert prevs == (chats.STATUS_NO_RIGHTS, chats.STATUS_LOST, chats.STATUS_OK)
    assert statuses == [chats.STATUS_OK, chats.STATUS_OK]
    assert recipients == [1, 2] and nobody == []
    assert known == (True, False)
    assert recent == [CHAT] and no_recent == []
    assert (mine, left, rest) == (1, [2], 1)


def test_link_recipients_fall_back_to_managers(run, database):
    async def check():
        user = await db.User.create(id=OTHER)
        feed = await db.Feed.create(link='https://example.com/recipients.xml', title='r')
        await db.Sub.create(user=user, feed=feed)
        try:
            return await chats.link_recipients(OTHER), await chats.chat_known(OTHER)
        finally:
            await user.delete()
            await feed.delete()

    assert in_fresh_task(run, check()) == (list(env.MANAGER), True)


def test_list_links_pages(run, database):
    async def check():
        user = 7770000100
        for i in range(10):
            await chats.link_chat(user, -1007770001000 - i, f't{i}', chats.KIND_CHANNEL,
                                  chats.STATUS_LOST if i == 0 else chats.STATUS_OK)
        try:
            first, pages = await chats.list_links(user, 1, size=4)
            last, _ = await chats.list_links(user, 99, size=4)  # clamped to the last page
            empty = await chats.list_links(user + 1, 1)
            return [link.title for link in first], pages, [link.title for link in last], empty
        finally:
            await db.models.ChatLink.filter(user_id=user).delete()

    first, pages, last, empty = in_fresh_task(run, check())
    assert first == ['t1', 't2', 't3', 't4'] and pages == 3  # ok rows first, by title
    assert last == ['t9', 't0'] and empty == ([], 0)


def test_touch_link_dedups(run, database, monkeypatch):
    monkeypatch.setattr(chats, '_touched', type(chats._touched)(maxsize=16, ttl=3600))
    chat = channel(forum=True)
    chat_id = -1007770000001

    async def check():
        chats.touch_link(3, chat)
        chats.touch_link(3, chat)
        for _ in range(10):  # let the background task finish
            await asyncio.sleep(0.05)
        rows = await db.models.ChatLink.filter(chat_id=chat_id, user_id=3)
        await db.models.ChatLink.filter(chat_id=chat_id, user_id=3).delete()
        return [(r.title, r.kind, r.status) for r in rows]

    assert in_fresh_task(run, check()) == [('Chat', chats.KIND_FORUM, chats.STATUS_OK)]
    assert len(chats._touched) == 1


def test_remember_topic_upserts(run, database):
    async def check():
        await chats.remember_topic(CHAT, 1, 'General')  # never stored
        await chats.remember_topic(CHAT, 10)  # unknown title
        await chats.remember_topic(CHAT, 10, 'Ten', chats.TOPIC_OPEN)
        await chats.remember_topic(CHAT, 10, state=chats.TOPIC_CLOSED)  # the title stays
        await chats.remember_topic(CHAT, 11, 'x' * 200)
        rows = await db.models.ChatTopic.filter(chat_id=CHAT).order_by('topic_id')
        await db.models.ChatTopic.filter(chat_id=CHAT).delete()
        return [(r.topic_id, r.title, r.state) for r in rows]

    assert in_fresh_task(run, check()) == [(10, 'Ten', chats.TOPIC_CLOSED), (11, 'x' * 128, chats.TOPIC_OPEN)]


def test_fetch_and_validate_topics(run, database, bot):
    async def check():
        fake = bot(topics=[forum_topic(5, 'Five'), forum_topic(6, 'Six', closed=True),
                           types.ForumTopicDeleted(id=7)])
        fetched = await chats.fetch_topics(CHAT, [0, 1, 5, 6, 7, 8] + list(range(100, 120)))
        chunks = [len(r.topics) for r in fake.requests]
        valid = await chats.validate_topic(CHAT, 5), await chats.validate_topic(CHAT, 6), \
            await chats.validate_topic(CHAT, 1)
        invalid = []
        for tid in (7, 9):
            try:
                await chats.validate_topic(CHAT, tid)
            except chats.TopicInvalid:
                invalid.append(tid)
        bot(error=RPCError(None, 'FLOOD_WAIT_5', 420))
        try:
            await chats.validate_topic(CHAT, 30)
        except chats.TopicInvalid:
            invalid.append(30)
        failed_fetch = await chats.fetch_topics(CHAT, [31])
        rows = {r.topic_id: (r.title, r.state) for r in await db.models.ChatTopic.filter(chat_id=CHAT)}
        await db.models.ChatTopic.filter(chat_id=CHAT).delete()
        return fetched, chunks, valid, invalid, failed_fetch, rows

    fetched, chunks, valid, invalid, failed_fetch, rows = in_fresh_task(run, check())
    assert chunks == [20, 4]  # 24 ids (General skipped) in chunks of 20
    assert {k: fetched[k] for k in (5, 6, 7, 8)} == {5: 0, 6: 1, 7: 2, 8: 2}  # missing from the answer = deleted
    assert valid == (chats.TOPIC_OPEN, chats.TOPIC_CLOSED, chats.TOPIC_OPEN)
    assert invalid == [7, 9, 30]
    assert failed_fetch == {}
    assert rows[5] == ('Five', 0) and rows[6] == ('Six', 1) and rows[7] == ('', 2) and rows[9] == ('', 2)
    assert 30 not in rows and 31 not in rows  # a failed request (e.g. flood) does not mark topics deleted


def test_known_topics_and_labels(run, database, bot):
    async def check():
        user = await db.User.create(id=CHAT, default_message_thread_id=40)
        feed = await db.Feed.create(link='https://example.com/known.xml', title='k')
        feed2 = await db.Feed.create(link='https://example.com/known2.xml', title='k2')
        await db.Sub.create(user=user, feed=feed, message_thread_id=30)  # deleted, but still used
        await db.Sub.create(user=user, feed=feed2, message_thread_id=99)  # not cached yet
        for tid, title, state in ((10, 'beta', 0), (20, 'Alpha', 1), (30, 'gone', 2), (50, 'old', 2)):
            await chats.remember_topic(CHAT, tid, title, state)
        try:
            fake = bot(topics=[forum_topic(99, 'Fresh'), forum_topic(40, 'Default')], entity=channel(forum=True))
            topics = [(t.topic_id, t.title) for t in await chats.known_topics(CHAT)]
            requested = sorted(fake.requests[0].topics)
            labels = [await chats.topic_label(CHAT, tid, 'en') for tid in (None, 1, 10, 20, 30)]
            bot(error=RPCError(None, 'CHANNEL_PRIVATE', 400), entity=channel(forum=True))
            labels.append(await chats.topic_label(CHAT, 77, 'en'))
            unknown = [(t.topic_id, t.title) for t in await chats.known_topics(OTHER)]
            bot(entity=channel())  # not a forum
            labels.append(await chats.topic_label(CHAT, 10, 'en'))
            labels.append(await chats.topic_label(7770000001, 10, 'en'))  # a user
            return topics, requested, labels, unknown
        finally:
            await user.delete()
            await feed.delete()
            await feed2.delete()
            await db.models.ChatTopic.filter(chat_id=CHAT).delete()

    topics, requested, labels, unknown = in_fresh_task(run, check())
    assert requested == [40, 99]  # only the topics in use that were not cached
    assert topics == [(20, 'Alpha'), (10, 'beta'), (40, 'Default'), (99, 'Fresh'), (30, 'gone')]
    assert labels == ['💬 General', '💬 General', 'beta', '🔒 Alpha', 'gone · ⚠️ deleted', 'Topic #77', None, None]
    assert unknown == []


def test_known_topics_keep_unfetched_topics(run, database, bot):
    async def check():
        user = await db.User.create(id=OTHER, default_message_thread_id=8)
        try:
            bot(error=RPCError(None, 'CHANNEL_PRIVATE', 400))
            return [(t.topic_id, t.title, t.pk) for t in await chats.known_topics(OTHER)]
        finally:
            await user.delete()

    assert in_fresh_task(run, check()) == [(8, '', None)]  # choosable, but not cached


def test_create_topic(run, database, bot):
    def updates(*items):
        return types.Updates(updates=list(items), users=[], chats=[], date=None, seq=0)

    created = types.UpdateNewChannelMessage(
        message=types.MessageService(id=501, peer_id=types.PeerChannel(7770000001), date=None,
                                     action=types.MessageActionTopicCreate(title='Feed', icon_color=0)),
        pts=1, pts_count=1)

    async def check():
        bot(updates=updates(types.UpdateMessageID(id=500, random_id=1), created))
        tid = await chats.create_topic(CHAT, 'Feed' + 'x' * 200)
        bot(updates=updates(types.UpdateMessageID(id=600, random_id=2)))
        fallback = await chats.create_topic(CHAT, 'Other')
        bot(updates=updates())
        try:
            await chats.create_topic(CHAT, 'None')
            missing = False
        except ValueError:
            missing = True
        rows = {r.topic_id: (len(r.title), r.state) for r in await db.models.ChatTopic.filter(chat_id=CHAT)}
        await db.models.ChatTopic.filter(chat_id=CHAT).delete()
        return tid, fallback, missing, rows

    assert in_fresh_task(run, check()) == (501, 600, True, {501: (128, 0), 600: (5, 0)})


def test_apply_new_feed_topic(run, database):
    async def check():
        group = await db.User.create(id=CHAT, default_message_thread_id=77)
        general = await db.User.create(id=OTHER, default_message_thread_id=1)
        dm = await db.User.create(id=7770000200)
        feeds = [await db.Feed.create(link=f'https://example.com/new-topic{i}.xml', title='n') for i in range(6)]
        new = await db.Sub.create(user=group, feed=feeds[0])
        placed = await db.Sub.create(user=group, feed=feeds[1], message_thread_id=55)
        here = await db.Sub.create(user=group, feed=feeds[2])
        stays = await db.Sub.create(user=general, feed=feeds[3])
        private = await db.Sub.create(user=dm, feed=feeds[4])
        foreign = await db.Sub.create(user=general, feed=feeds[5])
        try:
            await chats.apply_new_feed_topic(CHAT, [new.id, placed.id, foreign.id])  # the default of the chat
            await chats.apply_new_feed_topic(CHAT, [here.id], thread=88)  # where it was created wins
            await chats.apply_new_feed_topic(OTHER, [stays.id])  # General (1) is stored as NULL
            await chats.apply_new_feed_topic(dm.id, [private.id], thread=5)  # no topics in a DM
            return [(await db.Sub.get(id=s.id)).message_thread_id for s in (new, placed, here, stays, private, foreign)]
        finally:
            for user in (group, general, dm):
                await user.delete()
            for feed in feeds:
                await feed.delete()

    assert in_fresh_task(run, check()) == [77, 55, 88, None, None, None]


def test_backfill_links(run, database, bot, monkeypatch):
    from src.command import utils

    admin_in = {CHAT: (True, 'ChannelParticipantAdmin'), OTHER: (False, 'ChannelParticipant')}

    async def is_user_admin(chat_id, user_id):
        if chat_id > -10**12:  # what telethon does on GetParticipant in an old-fashioned group
            raise TypeError('Cannot cast InputPeerChat to any kind of InputChannel.')
        if chat_id not in admin_in:
            raise RPCError(None, 'CHANNEL_PRIVATE', 400)
        return admin_in[chat_id]

    monkeypatch.setattr(utils, 'is_user_admin', is_user_admin)
    manager = 7770000300

    async def check():
        bot(entity=channel(broadcast=True, edit_messages=True))
        users = [await db.User.create(id=i) for i in (CHAT, OTHER, -1007770000003, -777000004)]  # the last: old group
        feeds = [await db.Feed.create(link=f'https://example.com/backfill{i}.xml', title='b') for i in range(4)]
        for user, feed in zip(users, feeds):
            await db.Sub.create(user=user, feed=feed)
        try:
            count = await chats.backfill_links(manager)
            rows = [(r.chat_id, r.kind, r.status) for r in await db.models.ChatLink.filter(user_id=manager)]
            return count, rows
        finally:
            await db.models.ChatLink.filter(user_id=manager).delete()
            for x in users + feeds:
                await x.delete()

    assert in_fresh_task(run, check()) == (1, [(CHAT, chats.KIND_CHANNEL, chats.STATUS_NO_RIGHTS)])


def test_effective_options_reset_and_env_sync(run, database, monkeypatch):
    # the callbacks write env: restore it, other tests read env.MULTIUSER and env.LAZY_MEDIA_VALIDATION
    monkeypatch.setattr(env, 'MULTIUSER', env.MULTIUSER)
    monkeypatch.setattr(env, 'LAZY_MEDIA_VALIDATION', env.LAZY_MEDIA_VALIDATION)
    options = db.EffectiveOptions
    defaults = options.default_options

    async def check():
        try:
            await options.set('lazy_media_validation', 1 - defaults['lazy_media_validation'])
            await options.set('multiuser', 1 - defaults['multiuser'])
            after_set = options.lazy_media_validation, env.LAZY_MEDIA_VALIDATION, options.multiuser, env.MULTIUSER
            stored = await db.Option.filter(key__in=('multiuser', 'lazy_media_validation')).count()

            await options.reset('multiuser')
            after_reset = options.multiuser, env.MULTIUSER, await db.Option.filter(key='multiuser').exists()

            await options.cache()  # on start, the value in the DB beats env
            after_cache = env.LAZY_MEDIA_VALIDATION
            try:
                await options.reset('no_such_option')
                unknown = False
            except KeyError:
                unknown = True
            return after_set, stored, after_reset, after_cache, unknown
        finally:
            for key in ('multiuser', 'lazy_media_validation'):
                await options.reset(key)

    after_set, stored, after_reset, after_cache, unknown = in_fresh_task(run, check())
    lazy, multi = 1 - defaults['lazy_media_validation'], 1 - defaults['multiuser']
    assert after_set == (lazy, bool(lazy), multi, bool(multi)) and stored == 2
    assert after_reset == (defaults['multiuser'], bool(defaults['multiuser']), False)
    assert after_cache is bool(lazy)
    assert unknown
    assert options.multiuser == defaults['multiuser'] and env.MULTIUSER is bool(defaults['multiuser'])
    assert options.lazy_media_validation == defaults['lazy_media_validation']
