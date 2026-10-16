"""Channels, groups and topics of the button menu (src/command/menu_chats.py): membership of the bot, notifications,
the topic picker and topic references."""

import asyncio
import contextvars
import re
from types import SimpleNamespace

import pytest
from cachetools import TTLCache
from telethon import TelegramClient
from telethon.extensions import BinaryReader
from telethon.tl import functions, types

from src import db, env
from src.command import inner, menu_chats, ui
from src.command.inner import chats
from src.i18n import i18n

BOT = 7780000000
OWNER = 7780000010  # approved (state 1), admin of the chats
GUEST = 7780000011  # never approved
BARE, OTHER_BARE, THIRD_BARE = 7780000001, 7780000002, 7780000003
CHAT, OTHER, THIRD = (-1000000000000 - b for b in (BARE, OTHER_BARE, THIRD_BARE))
TAIL = f'%{BARE}'
MENU = re.compile(ui.MENU_RE.encode())


@pytest.fixture(scope='module')
def database(run):
    try:
        run(db.init())
        yield
    finally:
        run(db.close())


def in_fresh_task(run, aw):
    """Run in a task that did not inherit db.init()'s contextvars, like event handlers."""
    async def wrapper():
        return await aw

    return run(env.loop.create_task(wrapper(), context=contextvars.Context()))


def channel(broadcast=False, forum=False, creator=False, username=None, **rights):
    return types.Channel(id=BARE, title='News', photo=types.ChatPhotoEmpty(), date=None, broadcast=broadcast,
                         megagroup=not broadcast, forum=forum, creator=creator, username=username,
                         admin_rights=types.ChatAdminRights(**rights) if rights else None)


def forum_topic(tid, title, closed=False):
    return types.ForumTopic(id=tid, date=None, peer=types.PeerChannel(BARE), title=title, icon_color=0,
                            top_message=tid, read_inbox_max_id=0, read_outbox_max_id=0, unread_count=0,
                            unread_mentions_count=0, unread_reactions_count=0, unread_poll_votes_count=0,
                            from_id=types.PeerUser(1), notify_settings=types.PeerNotifySettings(), closed=closed)


class FakeBot:
    """get_entity gives `entity`, GetForumTopicsByIDRequest answers from `topics`, send_message is recorded."""

    def __init__(self, entity=None, topics=()):
        self.entity = entity
        self.topics = {t.id: t for t in topics}
        self.sent = []

    async def get_entity(self, _peer):
        if self.entity is None:
            raise ValueError('unknown entity')
        return self.entity

    async def get_input_entity(self, _peer):
        return types.InputPeerChannel(BARE, 0)

    async def __call__(self, request):
        assert isinstance(request, functions.messages.GetForumTopicsByIDRequest), request
        return SimpleNamespace(topics=[self.topics[i] for i in request.topics if i in self.topics])

    async def send_message(self, entity, message, **kwargs):
        self.sent.append((entity, message, kwargs.get('buttons')))


@pytest.fixture
def bot(monkeypatch):
    async def is_user_admin(_chat_id, _user_id):
        return True, 'ChannelParticipantAdmin'

    async def no_interval_update(_feed):
        pass

    monkeypatch.setattr(env, 'bot_id', BOT)
    monkeypatch.setattr(env, 'bot_peer', SimpleNamespace(username='rsstt_test_bot'))
    monkeypatch.setattr(menu_chats, 'is_user_admin', is_user_admin)
    monkeypatch.setattr(menu_chats, 'ADDED_NOTE_DELAY', 0)
    monkeypatch.setattr(menu_chats, '_notified', TTLCache(maxsize=64, ttl=86400))
    monkeypatch.setattr(menu_chats, '_just_linked', TTLCache(maxsize=64, ttl=60))
    monkeypatch.setattr(inner.utils, 'update_interval', no_interval_update)

    def install(**kwargs):
        fake = FakeBot(**kwargs)
        monkeypatch.setattr(env, 'bot', fake)
        chats._chats.clear()
        return fake

    return install


async def added_notes():
    """Wait for the delayed "added" notes the membership handler has spawned."""
    await asyncio.gather(*(t for t in asyncio.all_tasks() if t.get_coro().__name__ == '_notify_added_later'))


def datas(buttons):
    """Callback data (or URL) of every button."""
    out = []
    for row in buttons or ():
        for b in row:
            if isinstance(b.type, types.InlineButtonTypeCallback):
                out.append(b.type.data.decode())
            else:
                out.append(getattr(b.type, 'url', type(b.type).__name__))
    return out


def texts(buttons):
    return [b.text for row in buttons or () for b in row]


def bot_admin(post=True):
    return types.ChannelParticipantAdmin(BOT, promoted_by=OWNER, date=None,
                                         admin_rights=types.ChatAdminRights(post_messages=post or None,
                                                                            delete_messages=True))


KICKED = types.ChannelParticipantBanned(peer=types.PeerUser(BOT), kicked_by=OWNER, date=None, left=True,
                                        banned_rights=types.ChatBannedRights(until_date=None, view_messages=True))
RESTRICTED = types.ChannelParticipantBanned(peer=types.PeerUser(BOT), kicked_by=OWNER, date=None,
                                            banned_rights=types.ChatBannedRights(until_date=None, send_messages=True))
LEFT = types.ChannelParticipantLeft(peer=types.PeerUser(BOT))


def membership(prev, new, bare=BARE, actor=OWNER):
    return types.UpdateChannelParticipant(channel_id=bare, date=None, actor_id=actor, user_id=BOT, qts=0,
                                          prev_participant=prev, new_participant=new)


def test_request_peer_id():
    assert menu_chats.request_peer_id(100, menu_chats.PEER_CHANNEL, False) == 801
    bid = menu_chats.request_peer_id(100, menu_chats.PEER_GROUP, True)
    assert (bid >> 3, bid & 7) == (100, 6)
    assert menu_chats.request_peer_id(2**28 - 1, menu_chats.PEER_GROUP, True) < 2**31  # int32
    assert menu_chats.request_peer_id(2**28, menu_chats.PEER_GROUP, True) == menu_chats.PEER_GROUP  # no card


@pytest.mark.parametrize('kind, peer_type, rights', [
    (menu_chats.PEER_CHANNEL, types.RequestPeerTypeBroadcast, ('post_messages', 'edit_messages', 'delete_messages')),
    (menu_chats.PEER_GROUP, types.RequestPeerTypeChat, ('manage_topics', 'delete_messages')),
])
def test_peer_keyboard(kind, peer_type, rights):
    bid = menu_chats.request_peer_id(42, kind, True)
    markup = menu_chats.peer_keyboard(bid, lang='en')
    assert TelegramClient.build_reply_markup(markup) is markup
    assert bytes(BinaryReader(bytes(markup)).tgread_object()) == bytes(markup)
    pick, cancel = markup.rows[0].buttons[0], markup.rows[1].buttons[0]
    assert pick.type.button_id == bid and isinstance(pick.type.peer_type, peer_type)
    assert getattr(pick.type.peer_type, 'forum', None) is None  # forums are not excluded
    granted = pick.type.peer_type.bot_admin_rights.to_dict()
    assert sorted(k for k, v in granted.items() if v is True) == sorted(rights)
    assert cancel.text.startswith('✖️')  # caught by the cancel handler of reply keyboards


def test_membership_transitions(run, database, bot):
    fake = bot(entity=channel(broadcast=True, post_messages=True))

    async def handle(update):
        before = len(fake.sent)
        await menu_chats.on_bot_membership(update)
        await added_notes()
        statuses = set(await chats.ChatLink.filter(chat_id=CHAT).values_list('status', flat=True))
        state = await db.Sub.filter(user_id=CHAT).values_list('state', flat=True)
        return statuses, list(state), fake.sent[before:]

    async def check():
        await db.User.create(id=OWNER, state=1, lang='en')
        user = await db.User.create(id=CHAT, lang='en')
        feed = await db.Feed.create(link='https://example.com/membership.xml', title='m')
        await db.Sub.create(user=user, feed=feed, state=1)
        await chats.link_chat(OWNER, CHAT, 'News', chats.KIND_CHANNEL, chats.STATUS_OK)
        try:
            return [
                await handle(membership(bot_admin(), KICKED)),  # removed
                await handle(membership(bot_admin(), KICKED)),  # the same news again
                await handle(membership(LEFT, bot_admin(), actor=OWNER)),  # added back by its admin
                await handle(membership(bot_admin(), bot_admin(post=False))),  # demoted: no posting right
                await handle(membership(bot_admin(post=False), bot_admin())),  # promoted again
                await handle(membership(bot_admin(), RESTRICTED)),  # restricted: still there, cannot post
            ]
        finally:
            await db.User.filter(id__in=(OWNER, CHAT)).delete()
            await feed.delete()
            await chats.ChatLink.filter(chat_id=CHAT).delete()

    kicked, again, added, demoted, promoted, restricted = in_fresh_task(run, check())

    statuses, state, sent = kicked
    assert statuses == {chats.STATUS_LOST} and state == [0]  # the feeds are paused, the bot stays out of it
    [(to, text, buttons)] = sent
    assert to == OWNER and '“News”' in text
    assert datas(buttons) == ['https://t.me/rsstt_test_bot?startchannel&admin=post_messages+edit_messages'
                              '+delete_messages', f'm:rf{TAIL}', f'm:rm={BARE}']

    assert again[0] == {chats.STATUS_LOST} and again[2] == []

    statuses, state, sent = added
    assert statuses == {chats.STATUS_OK} and state == [0]  # resuming is up to the admin
    [(to, text, buttons)] = sent
    assert to == OWNER and text == '✅ I was added to “News”.'
    assert datas(buttons) == [f'm:a{TAIL}', f'm:h{TAIL}', f'activate_all_subs{TAIL}']

    statuses, _, sent = demoted
    assert statuses == {chats.STATUS_NO_RIGHTS}
    assert len(sent) == 1 and 'News' in sent[0][1]  # a loss after a comeback is news again

    statuses, _, sent = promoted
    assert statuses == {chats.STATUS_OK}
    [(to, text, buttons)] = sent
    assert to == OWNER and 'rights are back' in text and datas(buttons) == [f'activate_all_subs{TAIL}']

    assert restricted[0] == {chats.STATUS_NO_RIGHTS}


def test_all_subs_with_nothing_to_change(run, database, bot):
    # tortoise 1.x fails on a bulk_update of nothing: e.g. a chat lost while all its feeds are paused already
    async def check():
        user = await db.User.create(id=CHAT, lang='en')
        feed = await db.Feed.create(link='https://example.com/nothing.xml', title='n')
        await db.Sub.create(user=user, feed=feed, state=0)
        try:
            return (await inner.utils.activate_or_deactivate_all_subs(CHAT, activate=False),
                    await inner.utils.activate_or_deactivate_all_subs(OTHER, activate=True))
        finally:
            await user.delete()
            await feed.delete()

    assert in_fresh_task(run, check()) == ((), ())


def test_added_again_within_a_day(run, database, bot):
    """Added, removed and added back the same day: the second "added" note is news (it offers to resume)."""
    fake = bot(entity=channel(broadcast=True, post_messages=True))

    async def check():
        await db.User.create(id=OWNER, state=1, lang='en')
        user = await db.User.create(id=CHAT, lang='en')
        feed = await db.Feed.create(link='https://example.com/readded.xml', title='r')
        try:
            await menu_chats.on_bot_membership(membership(None, bot_admin()))
            await added_notes()
            await db.Sub.create(user=user, feed=feed, state=1)
            await menu_chats.on_bot_membership(membership(bot_admin(), KICKED))
            await menu_chats.on_bot_membership(membership(LEFT, bot_admin()))
            await added_notes()
            return fake.sent, await db.Sub.filter(user_id=CHAT).values_list('state', flat=True)
        finally:
            await db.User.filter(id__in=(OWNER, CHAT)).delete()
            await feed.delete()
            await chats.ChatLink.filter(chat_id=CHAT).delete()

    sent, states = in_fresh_task(run, check())
    added, lost, again = sent
    assert 'added' in added[1] and 'anymore' in lost[1] and states == [0]
    assert again[0] == OWNER and 'added' in again[1] and datas(again[2])[-1] == f'activate_all_subs{TAIL}'


def test_added_by_whom(run, database, bot, monkeypatch):
    fake = bot(entity=channel(post_messages=True))  # a group: any member may post

    async def check():
        await db.User.create(id=OWNER, state=1, lang='en')
        try:
            # a guest of the personal bot adds it to a chat: nothing to connect, nobody to tell
            await menu_chats.on_bot_membership(membership(None, bot_admin(), bare=OTHER_BARE, actor=GUEST))
            # a chat being connected through RequestPeer right now: connected, but no second note
            menu_chats._just_linked[THIRD] = True
            await menu_chats.on_bot_membership(membership(LEFT, bot_admin(), bare=THIRD_BARE, actor=OWNER))
            await added_notes()
            links = await chats.ChatLink.filter(chat_id__in=(OTHER, THIRD)).values_list('chat_id', 'user_id')
            return sorted(links), fake.sent
        finally:
            await db.User.filter(id=OWNER).delete()
            await chats.ChatLink.filter(chat_id__in=(OTHER, THIRD)).delete()

    links, sent = in_fresh_task(run, check())
    assert links == [(THIRD, OWNER)] and sent == []


def test_membership_errors_never_escape(run, database, bot):
    bot(entity=None)  # the chat cannot be fetched: the status is left alone

    async def check():
        await chats.link_chat(OWNER, CHAT, 'News', chats.KIND_GROUP, chats.STATUS_NO_RIGHTS)
        try:
            await menu_chats.on_bot_membership(membership(LEFT, bot_admin()))
            await menu_chats.on_bot_membership(SimpleNamespace(channel_id=None))  # broken update: logged only
            return await chats.ChatLink.filter(chat_id=CHAT).values_list('status', flat=True)
        finally:
            await chats.ChatLink.filter(chat_id=CHAT).delete()

    assert in_fresh_task(run, check()) == [chats.STATUS_NO_RIGHTS]


def test_lost_note_falls_back_to_managers(run, database, bot):
    fake = bot()

    async def check():
        user = await db.User.create(id=OTHER)
        feed = await db.Feed.create(link='https://example.com/lost.xml', title='l')
        await db.Sub.create(user=user, feed=feed, state=0)
        try:
            await menu_chats.notify_chat_lost(OTHER)  # nobody connected it: the managers are told
            await menu_chats.notify_chat_lost(OTHER)  # once a day
            return [to for to, *_ in fake.sent], fake.sent[0][1]
        finally:
            await user.delete()
            await feed.delete()

    recipients, text = in_fresh_task(run, check())
    assert recipients == list(env.MANAGER)
    assert str(OTHER) in text and 'Feeds paused: 1.' in text  # no registry row: the id stands for the title


def test_topic_problem_note(run, database, bot):
    fake = bot(entity=channel(forum=True))

    async def check():
        user = await db.User.create(id=CHAT, lang='en')
        await db.User.create(id=OWNER, state=1, lang='en')
        feeds = [await db.Feed.create(link=f'https://example.com/topic-note{i}.xml', title=f'F{i}') for i in (1, 2)]
        gone = await db.Sub.create(user=user, feed=feeds[0], message_thread_id=30)
        shut = await db.Sub.create(user=user, feed=feeds[1], message_thread_id=31, title='<b>mine</b>')
        await chats.link_chat(OWNER, CHAT, 'News', chats.KIND_FORUM)
        await chats.remember_topic(CHAT, 30, 'Old & gone')
        try:
            await menu_chats.notify_topic_problem(CHAT, gone.id, 30, 'deleted')
            await menu_chats.notify_topic_problem(CHAT, gone.id, 30, 'deleted')  # every failed post calls it
            await menu_chats.notify_topic_problem(CHAT, shut.id, 31, 'closed')
            await menu_chats.notify_topic_problem(OWNER, shut.id, 31, 'closed')  # a DM has no topics
            states = dict(await chats.ChatTopic.filter(chat_id=CHAT).values_list('topic_id', 'state'))
            return gone.id, shut.id, states, fake.sent
        finally:
            await db.User.filter(id__in=(CHAT, OWNER)).delete()
            for feed in feeds:
                await feed.delete()
            await chats.ChatLink.filter(chat_id=CHAT).delete()
            await chats.ChatTopic.filter(chat_id=CHAT).delete()

    gone, shut, states, sent = in_fresh_task(run, check())
    assert states == {30: chats.TOPIC_DELETED, 31: chats.TOPIC_CLOSED}
    assert [to for to, *_ in sent] == [OWNER, OWNER]
    (_, deleted_text, deleted_buttons), (_, closed_text, closed_buttons) = sent
    assert '“Old &amp; gone”' in deleted_text and '“F1”' in deleted_text
    assert datas(deleted_buttons) == [f'm:tp={gone}|1{TAIL}', f'm:tr=30{TAIL}']
    assert '“Topic #31”' in closed_text and '&lt;b&gt;mine&lt;/b&gt;' in closed_text
    assert datas(closed_buttons) == [f'm:tp={shut}|1{TAIL}']  # nothing to recreate


@pytest.mark.parametrize('text, expected', [
    ('hello', (None, 'menu_err_topic_ref')),
    ('0', (None, None)),  # General
    ('1', (None, None)),
    ('45', (45, None)),
    (f'https://t.me/c/{BARE}/45/1050', (45, None)),
    (f'https://t.me/c/{OTHER_BARE}/45', (None, 'menu_err_topic_other_chat')),
    ('https://t.me/myforum/45', (45, None)),  # the username of the chat, any case
    ('https://t.me/AltName/45', (45, None)),  # one of its collectible usernames
    ('https://t.me/someone/45', (None, 'menu_err_topic_other_chat')),
    ('46', (None, 'menu_err_topic_ref')),  # no such topic
])
def test_topic_from_text(run, database, bot, text, expected):
    entity = channel(forum=True, username='MyForum')
    entity.usernames = [types.Username('AltName', active=True)]
    bot(entity=entity, topics=[forum_topic(45, 'Topic')])

    async def check():
        try:
            return await menu_chats.topic_from_text(CHAT, text)
        finally:
            await chats.ChatTopic.filter(chat_id=CHAT).delete()

    assert in_fresh_task(run, check()) == expected


def test_topic_picker(run, database, bot):
    bot(entity=channel(forum=True, manage_topics=True))

    def callback(is_group=False, topic=None):
        msg = SimpleNamespace(reply_to=types.MessageReplyHeader(forum_topic=True, reply_to_msg_id=topic)
                              if topic else None)

        async def get_message():
            return msg

        return SimpleNamespace(is_group=is_group, get_message=get_message)

    async def check():
        user = await db.User.create(id=CHAT, lang='en', default_message_thread_id=20)
        feed = await db.Feed.create(link='https://example.com/picker.xml', title='Feed')
        sub = await db.Sub.create(user=user, feed=feed, message_thread_id=10)
        await chats.remember_topic(CHAT, 10, 'beta')
        await chats.remember_topic(CHAT, 20, 'Alpha', chats.TOPIC_CLOSED)
        for tid in range(100, 112):
            await chats.remember_topic(CHAT, tid, f'z{tid}')
        try:
            picked = {
                mode: await menu_chats.topic_picker(callback(), lang='en', chat_id=CHAT, tail=TAIL, mode=mode,
                                                    sub_id=sub.id if mode == 'sub' else 0, page=1)
                for mode in ('sub', 'def', 'all')
            }
            second = await menu_chats.topic_picker(callback(), lang='en', chat_id=CHAT, tail=TAIL, mode='sub',
                                                   sub_id=sub.id, page=2)
            in_group = await menu_chats.topic_picker(callback(is_group=True, topic=100), lang='en', chat_id=CHAT,
                                                     tail='', mode='def', sub_id=0, page=1)
            return sub.id, picked, second, in_group
        finally:
            await user.delete()
            await feed.delete()
            await chats.ChatTopic.filter(chat_id=CHAT).delete()

    sub, picked, second, in_group = in_fresh_task(run, check())

    text, buttons = picked['sub']
    assert '“Feed”' in text and 'Now: beta' in text
    assert texts(buttons)[:4] == ['💬 General', '🔒 Alpha', '✓ beta', '# z100']  # General first, then by title
    assert datas(buttons)[:4] == [f'm:ts={sub},0{TAIL}', f'm:ts={sub},20{TAIL}', 'InlineButtonTypeDisabled',
                                  f'm:ts={sub},100{TAIL}']
    assert datas(buttons)[-5:] == ['InlineButtonTypeDisabled', f'm:tp={sub}|2{TAIL}', f'm:tn={sub}{TAIL}',
                                   f'm:in=tp,{sub}{TAIL}', f'set={sub}|1{TAIL}']  # pager, new, by link, back
    for data in datas(buttons):
        assert len(data.encode()) <= 64
        assert data.startswith(('set=', 'Inline', 'null')) or MENU.match(data.encode()), data

    text, buttons = picked['def']
    assert 'Now: 🔒 Alpha' in text and '✓ Alpha' in texts(buttons)
    assert f'm:in=tp,0{TAIL}' in datas(buttons) and f'm:tn=0{TAIL}' not in datas(buttons)
    assert datas(buttons)[-1] == f'm:h{TAIL}'

    text, buttons = picked['all']
    assert 'all feeds (1)' in text
    assert datas(buttons)[:2] == [f'm:mt=0{TAIL}', f'm:mt=20{TAIL}'] and '✓' not in ''.join(texts(buttons))
    assert not any(d.startswith('m:in=') for d in datas(buttons)) and datas(buttons)[-1] == f'm:ma{TAIL}'

    assert texts(second[1])[:5] == ['# z107', '# z108', '# z109', '# z110', '# z111']  # 15 items: 10 a page

    _, buttons = in_group
    assert texts(buttons)[0] == '📍 Here: “z100”' and datas(buttons)[0] == 'm:ts=0,100'
    assert buttons[0][0].style.bg_success


def test_on_topic_action(run, database):
    def event(chat_id, action, topic=None):
        msg = SimpleNamespace(id=60, action=action, reply_to=types.MessageReplyHeader(
            forum_topic=True, reply_to_msg_id=topic) if topic else None)
        return SimpleNamespace(chat_id=chat_id, action_message=msg)

    async def check():
        await chats.link_chat(OWNER, CHAT, 'News', chats.KIND_FORUM)
        try:
            await menu_chats.on_topic_action(event(CHAT, types.MessageActionTopicCreate(title='New', icon_color=0)))
            await menu_chats.on_topic_action(event(CHAT, types.MessageActionTopicEdit(closed=True), topic=60))
            await menu_chats.on_topic_action(event(CHAT, types.MessageActionTopicEdit(title='Renamed'), topic=60))
            await menu_chats.on_topic_action(event(CHAT, types.MessageActionTopicEdit(closed=True)))  # General
            await menu_chats.on_topic_action(event(OTHER, types.MessageActionTopicCreate(title='x', icon_color=0)))
            return await chats.ChatTopic.filter(chat_id__in=(CHAT, OTHER)).values_list('chat_id', 'topic_id',
                                                                                     'title', 'state')
        finally:
            await chats.ChatLink.filter(chat_id=CHAT).delete()
            await chats.ChatTopic.filter(chat_id__in=(CHAT, OTHER)).delete()

    # the state is kept by an edit that does not touch it; an unknown chat is not cached
    assert in_fresh_task(run, check()) == [(CHAT, 60, 'Renamed', chats.TOPIC_CLOSED)]


def test_requested_peer(run, database, bot, monkeypatch):
    fake = bot(entity=channel(broadcast=True, post_messages=True))
    edited, subscribed = [], []
    roles = {}  # who is in the chat: user id -> is admin

    async def is_self_admin(_chat_id):
        return roles.get(BOT)

    async def is_user_admin(_chat_id, user_id):
        return roles.get(user_id), None

    async def get_messages(_chat, ids):
        return SimpleNamespace(id=ids, entities=[types.MessageEntityTextUrl(0, 4, 'https://example.com/peer.xml')])

    async def edit_message(chat, msg_id, text, **_):
        edited.append((chat, msg_id, text))

    async def subscribe_url(chat_id, url, *, lang):
        subscribed.append((chat_id, url))
        user, _ = await db.User.get_or_create(id=chat_id)
        feed, _ = await db.Feed.get_or_create(link=url, defaults={'title': 'Peer feed'})
        sub = await db.Sub.create(user=user, feed=feed)
        return await db.Sub.get(id=sub.id).prefetch_related('feed', 'user'), None

    monkeypatch.setattr(menu_chats, 'is_self_admin', is_self_admin)
    monkeypatch.setattr(menu_chats, 'is_user_admin', is_user_admin)
    monkeypatch.setattr(menu_chats.menu_home, 'subscribe_url', subscribe_url)
    fake.get_messages, fake.edit_message = get_messages, edit_message

    def shared(bid):
        answered = []

        async def respond(text, **kwargs):
            answered.append((text, kwargs.get('buttons')))

        action = types.MessageActionRequestedPeerSentMe(
            button_id=bid, peers=[types.RequestedPeerChannel(channel_id=BARE, title='News')])
        return SimpleNamespace(is_private=True, is_group=False, chat_id=OWNER, respond=respond,
                               action_message=SimpleNamespace(action=action)), answered

    async def check():
        handle = menu_chats.on_requested_peer.__wrapped__
        bid = menu_chats.request_peer_id(500, menu_chats.PEER_CHANNEL, True)
        results = []
        try:
            for role in ({}, {BOT: True}, {BOT: True, OWNER: True}):  # bot missing, user no admin, fine
                roles.clear()
                roles.update(role)
                event, answered = shared(bid if role.get(OWNER) else menu_chats.PEER_CHANNEL)
                await handle(event, lang='en', chat_id=OWNER)
                results.append(answered)
            event, answered = shared(menu_chats.PEER_CHANNEL)  # from the home screen: no card to subscribe
            await handle(event, lang='en', chat_id=OWNER)
            results.append(answered)
            links = await chats.ChatLink.filter(chat_id=CHAT).values_list('user_id', 'status')
            chat_row = await db.User.get_or_none(id=CHAT)
            # a manager has banned the chat: an admin of it may not connect and subscribe it again
            await db.User.filter(id=CHAT).update(state=-1)
            await chats.ChatLink.filter(chat_id=CHAT).delete()
            event, answered = shared(bid)
            await handle(event, lang='en', chat_id=OWNER)
            results.append(answered)
            relinked = await chats.ChatLink.filter(chat_id=CHAT).exists()
            return results, links, chat_row is not None, relinked
        finally:
            await db.Sub.filter(user_id=CHAT).delete()
            await db.Feed.filter(link='https://example.com/peer.xml').delete()
            await db.User.filter(id=CHAT).delete()
            await chats.ChatLink.filter(chat_id=CHAT).delete()

    (missing, not_admin, from_card, from_home, banned), links, has_row, relinked = in_fresh_task(run, check())
    [(text, buttons)] = missing
    assert 'I can\'t see myself in “News”' in text
    assert datas(buttons) == ['https://t.me/rsstt_test_bot?startchannel&admin=post_messages+edit_messages'
                              '+delete_messages', f'm:h{TAIL}']
    [(text, buttons)] = not_admin
    assert text == 'You are not an admin of “News”.' and isinstance(buttons, types.ReplyKeyboardHide)

    [(text, buttons)] = from_card  # connected; the preview card turns into S4
    assert text == '✅ Connected: News' and isinstance(buttons, types.ReplyKeyboardHide)
    assert subscribed == [(CHAT, 'https://example.com/peer.xml')]
    [(chat, msg_id, done)] = edited
    assert (chat, msg_id) == (OWNER, 500) and 'Peer feed' in done

    connected, (home, buttons) = from_home  # S1c of the chat
    assert connected[0] == '✅ Connected: News' and 'News' in home and f'm:dc{TAIL}' in datas(buttons)
    assert links == [(OWNER, chats.STATUS_OK)] and has_row

    [(text, buttons)] = banned
    assert text == "You don't have permission to use this command." and isinstance(buttons, types.ReplyKeyboardHide)
    assert not relinked and len(subscribed) == 1  # neither connected nor subscribed


def test_screens(run, database, bot):
    bot(entity=channel(forum=True))

    async def check():
        user = await db.User.create(id=CHAT, lang='en', default_message_thread_id=10)
        feeds = [await db.Feed.create(link=f'https://example.com/screen{i}.xml', title=f'S{i}') for i in range(4)]
        subs = [await db.Sub.create(user=user, feed=feeds[i], message_thread_id=tid, state=1 if i else 0)
                for i, tid in enumerate((None, 10, 10, 30))]
        await chats.remember_topic(CHAT, 10, 'Ten')
        await chats.remember_topic(CHAT, 30, 'Gone', chats.TOPIC_DELETED)
        await chats.link_chat(OWNER, CHAT, 'Forum', chats.KIND_FORUM)
        await chats.link_chat(OWNER, OTHER, 'Muted channel', chats.KIND_CHANNEL, chats.STATUS_NO_RIGHTS)
        await chats.link_chat(OWNER, THIRD, 'Lost group', chats.KIND_GROUP, chats.STATUS_LOST)
        try:
            return [s.id for s in subs], (
                await menu_chats.chats_screen(OWNER, 1, lang='en'),
                await menu_chats.topics_screen(CHAT, lang='en', tail=TAIL),
                await menu_chats.topic_list_screen(CHAT, 30, 1, lang='en', tail=TAIL),
                await menu_chats.topic_list_screen(CHAT, 10, 1, lang='en', tail=TAIL),
                await menu_chats.pull_screen(CHAT, 10, 1, lang='en', tail=TAIL),
                await menu_chats.pull_screen(CHAT, 0, 1, lang='en', tail=TAIL),
            )
        finally:
            await user.delete()
            for feed in feeds:
                await feed.delete()
            await chats.ChatLink.filter(user_id=OWNER).delete()
            await chats.ChatTopic.filter(chat_id=CHAT).delete()

    ids, (chat_list, topics, gone, ten, pull_ten, pull_general) = in_fresh_task(run, check())

    _, buttons = chat_list  # ok rows first, then no rights, then lost
    assert texts(buttons)[:3] == ['👥 Forum 💬 · 4', '🚫 Muted channel · no rights', '⚠️ Lost group · no access']
    assert datas(buttons)[:3] == [f'm:h{TAIL}', f'm:h%{OTHER_BARE}', f'm:rm={THIRD_BARE},1']
    assert datas(buttons)[3:] == ['m:pc', 'm:pg', 'm:h']  # one page: no pager

    _, buttons = topics
    assert texts(buttons) == ['💬 General · 1', '🗑 Gone · 1', '# Ten · 2', '◂ Back']
    assert datas(buttons)[:3] == [f'm:l=0|1{TAIL}', f'm:l=30|1{TAIL}', f'm:l=10|1{TAIL}']

    text, buttons = gone
    assert 'Gone · ⚠️ deleted' in text and 'feeds: 1' in text
    assert datas(buttons)[:4] == [f'm:tr=30{TAIL}', f'm:pm=30|1{TAIL}', f'm:ts=0,30{TAIL}', f'm:lt{TAIL}']
    assert f'set={ids[3]}|1{TAIL}' in datas(buttons)

    text, buttons = ten  # the topic for new feeds: no "make default", nothing to recreate
    assert datas(buttons)[:2] == [f'm:pm=10|1{TAIL}', f'm:lt{TAIL}']
    assert {f'set={ids[1]}|1{TAIL}', f'set={ids[2]}|1{TAIL}'} <= set(datas(buttons))

    text, buttons = pull_ten  # the feeds outside topic 10, newest first
    assert texts(buttons)[:2] == ['S3', '⏸ S0']
    assert datas(buttons) == [f'm:ts={ids[3]},10,p|1{TAIL}', f'm:ts={ids[0]},10,p|1{TAIL}', f'm:l=10|1{TAIL}']

    _, buttons = pull_general
    assert texts(buttons)[:3] == ['S3', 'S2', 'S1']


def test_language_of_a_chat_is_not_the_one_of_the_menu(run, database, bot, monkeypatch):
    from src.command import misc

    shown, scoped = [], []

    async def show_home(event, *, lang, chat_id, toast=None, edit=None):
        shown.append((lang, chat_id, toast))

    async def set_bot_commands(**kwargs):
        scoped.append(kwargs)

    monkeypatch.setattr(menu_chats.menu_home, 'show_home', show_home)
    monkeypatch.setattr(misc, 'set_bot_commands', set_bot_commands)

    def pressed(data):
        return SimpleNamespace(data=data.encode(), chat_id=OWNER, sender_id=OWNER, is_private=True)

    async def check():
        try:
            # S1c of a channel → 🌐 → Deutsch: the posts of the channel, the menu stays in the language of the DM
            await misc.callback_set_lang.__wrapped__(pressed(f'set_lang=de{TAIL}'), lang='ru', chat_id=CHAT)
            await misc.callback_set_lang.__wrapped__(pressed('set_lang=de'), lang='ru', chat_id=OWNER)  # own DM
            return dict(await db.User.filter(id__in=(CHAT, OWNER)).values_list('id', 'lang'))
        finally:
            await db.User.filter(id__in=(CHAT, OWNER)).delete()

    langs = in_fresh_task(run, check())
    assert langs == {CHAT: 'de', OWNER: 'de'}
    assert shown == [('ru', CHAT, i18n['ru']['menu_saved']), ('de', OWNER, None)]
    assert scoped == []  # no chat scope of commands for a user who is no manager
