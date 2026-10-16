"""Who may use what: command_gatekeeper (src/command/utils.py) on real telethon events with a fake client."""

import asyncio
import itertools
import re
import struct
import sys
from types import SimpleNamespace

import pytest
from cachetools import TTLCache
from telethon import events, utils as tl_utils
from telethon.errors import (BadRequestError, ChannelPrivateError, ChatWriteForbiddenError, TopicDeletedError,
                             UserNotParticipantError)
from telethon.tl import types
from telethon.tl.functions.channels import GetParticipantRequest

import src.command
from src import db, env
from src.command import inner, ui, utils
from src.command.utils import command_gatekeeper
from src.i18n import i18n

BOT = 7120000000
MANAGER = 7120000001
OWNER = 7120000002  # approved user, admin of CHANNEL and GROUP
MEMBER = 7120000003  # approved user, plain member of GROUP
GUEST = 7120000004  # never approved (state 0)
BANNED = 7120000005  # state -1
GUEST2 = 7120000006  # a guest that only presses buttons
CHANNEL_BARE, GROUP_BARE, GHOST_BARE = 7120000101, 7120000102, 7120000103  # GHOST: the bot is not a member
CHANNEL_ID, GROUP_ID, GHOST_ID = (-1000000000000 - b for b in (CHANNEL_BARE, GROUP_BARE, GHOST_BARE))

EN = i18n['en']
_ids = itertools.count(1)


def admin(user_id):
    return types.ChannelParticipantAdmin(user_id, promoted_by=1, date=None, admin_rights=types.ChatAdminRights())


def member(user_id):
    return types.ChannelParticipant(user_id, date=None)


class FakeBot:
    """The client methods the gatekeeper and its helpers call, answering from `entities` and `roles`."""

    def __init__(self):
        self._self_id = BOT
        self._mb_entity_cache = {}  # .get() gives None: telethon then builds input peers from the entities
        self.entities = {}  # marked id -> User | Channel
        self.roles = {}  # (marked chat id, user id) -> participant factory; missing: not a participant
        self.kicked = set()  # marked chat ids where GetParticipant gives CHANNEL_PRIVATE: the bot was removed
        self.sent = []
        self.deleted = []

    def add(self, *entities):
        for entity in entities:
            self.entities[tl_utils.get_peer_id(entity)] = entity

    async def get_entity(self, peer):
        key = peer if isinstance(peer, int) else tl_utils.get_peer_id(peer)
        if key not in self.entities:
            raise ValueError(f'Could not find the input entity for {peer!r}')
        return self.entities[key]

    async def get_input_entity(self, peer):
        return tl_utils.get_input_peer(await self.get_entity(peer))

    async def __call__(self, request):
        assert isinstance(request, GetParticipantRequest), request
        chat_id, user_id = tl_utils.get_peer_id(request.channel), request.participant.user_id
        if chat_id in self.kicked:
            raise ChannelPrivateError(request)
        role = self.roles.get((chat_id, user_id))
        if role is None:
            raise UserNotParticipantError(request)
        return types.channels.ChannelParticipant(participant=role(user_id), chats=[], users=[])

    async def send_message(self, entity, message, **kwargs):
        self.sent.append((entity, message, kwargs))
        return SimpleNamespace(id=10000 + len(self.sent))

    async def delete_messages(self, entity, ids, **_):
        self.deleted.append((entity, ids))


def user(user_id):
    return types.User(id=user_id, access_hash=1, first_name=f'U{user_id}')


def channel(bare, broadcast=False):
    return types.Channel(id=bare, title=f'C{bare}', photo=types.ChatPhotoEmpty(), date=None, access_hash=1,
                         broadcast=broadcast, megagroup=not broadcast)


def message(bot, sender, text='/test', chat=None, *, from_peer=None, reply_to=None, pattern=None):
    """A NewMessage event as telethon builds it; returns (event, texts the bot answered with)."""
    peer = tl_utils.get_peer(chat) if chat is not None else types.PeerUser(sender.id)
    msg = types.Message(id=next(_ids), peer_id=peer, date=None, message=text, reply_to=reply_to,
                        from_id=from_peer or tl_utils.get_peer(sender))
    event = events.NewMessage.Event(msg)
    event._entities = {tl_utils.get_peer_id(e): e for e in (sender, chat) if e is not None}
    event._set_client(bot)
    event.pattern_match = re.match(pattern, text) if pattern else None
    answered = []

    async def respond(text_, *_, **__):
        answered.append(text_)

    async def delete(*_, **__):
        answered.append('<deleted>')

    event.respond = event.reply = respond
    event.delete = delete
    return event, answered


def callback(bot, sender, data, chat=None, *, msg_id=50):
    """A CallbackQuery event as telethon builds it; returns (event, texts the bot answered with)."""
    peer = tl_utils.get_peer(chat) if chat is not None else types.PeerUser(sender.id)
    query = types.UpdateBotCallbackQuery(query_id=1, user_id=sender.id, peer=peer, msg_id=msg_id, chat_instance=0,
                                         data=data.encode())
    event = events.CallbackQuery.Event(query, peer, msg_id)
    event._entities = {tl_utils.get_peer_id(e): e for e in (sender, chat) if e is not None}
    event._set_client(bot)
    event.pattern_match = re.compile(ui.MENU_RE.encode()).match(data.encode())
    answered = []

    async def answer(message_=None, *_, alert=False, **__):
        event._answered = True
        answered.append((message_, alert))

    async def get_message():
        return SimpleNamespace(id=msg_id, reply_to=None)

    event.answer = answer
    event.get_message = get_message
    return event, answered


@pytest.fixture(scope='module')
def database(run):
    try:
        run(db.init())
        for user_id, state in ((OWNER, 1), (MEMBER, 1), (GUEST, 0), (BANNED, -1), (GUEST2, 0)):
            run(db.User.update_or_create(defaults={'state': state, 'lang': 'null'}, id=user_id))
        yield
    finally:
        run(db.close())


@pytest.fixture
def bot(run, monkeypatch, database):
    fake = FakeBot()
    fake.add(*(user(i) for i in (BOT, MANAGER, OWNER, MEMBER, GUEST, BANNED, GUEST2)),
             channel(CHANNEL_BARE, broadcast=True), channel(GROUP_BARE), channel(GHOST_BARE))
    for chat_id in (CHANNEL_ID, GROUP_ID):
        fake.roles[(chat_id, BOT)] = admin
        fake.roles[(chat_id, OWNER)] = admin
    fake.roles[(GROUP_ID, MEMBER)] = member
    fake.roles[(GHOST_ID, OWNER)] = admin
    monkeypatch.setattr(env, 'bot', fake)
    monkeypatch.setattr(env, 'bot_id', BOT)
    monkeypatch.setattr(env, 'MANAGER', {MANAGER})
    monkeypatch.setattr(utils, 'is_user_admin', utils.is_user_admin.__wrapped__)  # no 20 s cache between cases
    monkeypatch.setattr(ui, 'PENDING', TTLCache(maxsize=64, ttl=600))
    monkeypatch.setattr(ui, 'PENDING_DM', TTLCache(maxsize=64, ttl=600))
    yield fake
    drain(run)  # e.g. the chat registry writes of touch_link, before the fake bot goes away


@pytest.fixture
def multiuser(run):
    """Switch the access mode like the admin menu does, back to the env default afterwards."""
    def switch(value):
        run(db.EffectiveOptions.set('multiuser', value))

    yield switch
    run(db.EffectiveOptions.reset('multiuser'))


def drain(run):
    """Let the background tasks the gatekeeper started (access request, chat registry) finish."""
    pending = [t for t in asyncio.all_tasks(env.loop) if not t.done()]
    if pending:
        run(asyncio.wait(pending, timeout=5))


@pytest.fixture
def seen():
    return []


@pytest.fixture
def handler(seen):
    @command_gatekeeper(only_manager=False)
    async def handle(event, *_, lang=None, chat_id=None, **__):
        seen.append(chat_id)

    return handle


def call(run, handler, event):
    with pytest.raises(events.StopPropagation):  # the gatekeeper always stops the chain
        run(handler(event))


TARGET = r'/test(\s+(?P<target>(-100|\+)\d+))?'


def test_dm_without_target(run, bot, handler, seen):
    event, answered = message(bot, user(OWNER))
    call(run, handler, event)
    assert seen == [OWNER] and answered == []


@pytest.mark.parametrize('data_tail, expected', [
    (f'%{GROUP_BARE}', GROUP_ID),  # menu tail of a group
    (f'%{CHANNEL_BARE}', CHANNEL_ID),
])
def test_dm_callback_with_tail_of_an_admin(run, bot, handler, seen, data_tail, expected):
    event, answered = callback(bot, user(OWNER), f'm:h{data_tail}')
    call(run, handler, event)
    assert seen == [expected] and answered == []


def test_dm_command_with_target_of_an_admin(run, bot, handler, seen):
    event, _ = message(bot, user(OWNER), f'/test {GROUP_ID}', pattern=TARGET)
    call(run, handler, event)
    assert seen == [GROUP_ID]


def test_dm_tail_of_a_non_admin(run, bot, handler, seen):
    event, answered = callback(bot, user(MEMBER), f'm:h%{GROUP_BARE}')
    call(run, handler, event)
    assert seen == [] and answered == [(EN['permission_denied_not_chat_admin'], True)]


def test_dm_tail_of_a_chat_without_the_bot(run, bot, handler, seen):
    event, answered = callback(bot, user(OWNER), f'm:h%{GHOST_BARE}')
    call(run, handler, event)
    assert seen == [] and answered == [(EN['permission_denied_bot_not_member'], True)]


def test_old_upstream_tail_of_a_channel_is_a_user(run, bot, handler, seen):
    # '%+<bare>' (the upstream bug) names a user id. The FakeBot knows no such user; real telethon may still resolve
    # the channel by its bare id from _mb_entity_cache, which is harmless: the admin checks below run on that channel
    event, answered = callback(bot, user(OWNER), f'm:h%+{CHANNEL_BARE}')
    call(run, handler, event)
    assert seen == [] and answered == [(EN['channel_or_group_not_found'], True)]


@pytest.mark.parametrize('where', ['entity', 'participant'])
def test_tail_of_a_channel_the_bot_lost(run, bot, handler, seen, no_leaving, where):
    # e.g. 🔍 Check in the notice that the bot was removed: Telegram answers CHANNEL_PRIVATE
    if where == 'entity':
        async def get_entity(peer):
            raise ChannelPrivateError(None)

        bot.get_entity = get_entity
    else:
        bot.kicked.add(CHANNEL_ID)
    event, answered = callback(bot, user(OWNER), f'm:rf%{CHANNEL_BARE}')
    call(run, handler, event)
    assert seen == [] and no_leaving == []  # never the subs of the DM of the user who pressed
    expected = 'channel_or_group_not_found' if where == 'entity' else 'permission_denied_bot_not_member'
    assert answered == [(EN[expected], True)]


def test_group_falls_back_to_the_lang_of_the_sender(run, bot, handler, seen):
    # neither the group nor Telegram (no lang_code) gives a language: the setting of the sender counts
    run(db.User.update_or_create(defaults={'lang': 'null'}, id=GROUP_ID))
    run(db.User.filter(id=MEMBER).update(lang='ru'))
    try:
        event, answered = callback(bot, user(MEMBER), 'm:h', channel(GROUP_BARE))
        call(run, handler, event)
    finally:
        run(db.User.filter(id=MEMBER).update(lang='null'))
    assert seen == [] and answered == [(i18n['ru']['permission_denied_not_chat_admin'], True)]


def inline_query(bot, sender, peer_type):
    query = types.UpdateBotInlineQuery(query_id=1, user_id=sender.id, query='', offset='', peer_type=peer_type)
    event = events.InlineQuery.Event(query)
    event._entities = {sender.id: sender}
    event._set_client(bot)
    answered = []

    async def answer(*_, switch_pm=None, **__):
        event._answered = True
        answered.append(switch_pm)

    event.answer = answer
    return event, answered


@pytest.mark.parametrize('allowed', [True, False])
def test_inline_in_the_private_chat_of_others(run, bot, seen, allowed):
    @command_gatekeeper(allow_in_others_private_chat=allowed)  # through the partial of the decorator
    async def handle(event, *_, chat_id=None, **__):
        seen.append(chat_id)

    event, answered = inline_query(bot, user(OWNER), types.InlineQueryPeerTypePM())
    call(run, handle, event)
    if allowed:
        assert seen == [OWNER] and answered == []
    else:
        assert seen == [] and answered == [EN['permission_denied_switch_pm']]


def test_group_callback_from_member_and_admin(run, bot, handler, seen):
    event, answered = callback(bot, user(MEMBER), 'm:h', channel(GROUP_BARE))
    call(run, handler, event)
    assert seen == [] and answered == [(EN['permission_denied_not_chat_admin'], True)]

    inner.chats._touched.pop((OWNER, GROUP_ID), None)
    event, answered = callback(bot, user(OWNER), 'm:h', channel(GROUP_BARE))
    call(run, handler, event)
    assert seen == [GROUP_ID] and answered == []
    assert (OWNER, GROUP_ID) in inner.chats._touched  # the registry hook ran
    drain(run)
    assert run(inner.chats.ChatLink.filter(user_id=OWNER, chat_id=GROUP_ID).exists())


@pytest.mark.parametrize('mode', [0, 1])
def test_anonymous_admin_is_never_served(run, bot, handler, seen, multiuser, mode):
    multiuser(mode)
    group = channel(GROUP_BARE)
    event, answered = message(bot, group, '/test', group, from_peer=types.PeerChannel(GROUP_BARE))
    call(run, handler, event)
    assert seen == []
    if mode:
        assert answered == []  # dropped silently: channel messages are none of the bot's business


@pytest.mark.parametrize('mode', [0, 1])
def test_guest_and_access_mode(run, bot, handler, seen, multiuser, mode):
    multiuser(mode)
    event, answered = callback(bot, user(GUEST2), 'm:h')
    call(run, handler, event)
    if mode:
        assert seen == [GUEST2] and answered == []
    else:
        assert seen == [] and answered == [(EN['permission_denied_no_permission'], True)]  # no request on buttons


@pytest.mark.parametrize('mode', [0, 1])
def test_banned_user(run, bot, handler, seen, multiuser, mode):
    multiuser(mode)
    event, answered = message(bot, user(BANNED))
    call(run, handler, event)
    drain(run)
    assert seen == [] and answered == [EN['permission_denied_no_permission']]
    assert BANNED not in utils.ACCESS_REQUESTED and bot.sent == []


def test_guest_requests_access_once_a_day(run, bot, handler, seen, multiuser):
    multiuser(0)
    utils.ACCESS_REQUESTED.pop(GUEST, None)
    for _ in range(2):
        event, answered = message(bot, user(GUEST), 'hello')
        call(run, handler, event)
        drain(run)
        assert answered == [EN['menu_access_guest']]
    assert seen == []
    assert len(bot.sent) == 1
    to, text, kwargs = bot.sent[0]
    assert to == MANAGER and str(GUEST) in text and kwargs['parse_mode'] == 'html'
    datas = [b.type.data for row in kwargs['buttons'] for b in row]
    assert datas == [f'set_user={GUEST},1'.encode(), f'set_user={GUEST},-1'.encode()]


@pytest.fixture
def no_leaving(monkeypatch):
    calls = []

    async def leave_chat(chat_id):
        calls.append(('leave', chat_id))

    async def activate_or_deactivate_all_subs(chat_id, activate):
        calls.append(('pause' if not activate else 'resume', chat_id))

    async def notify_chat_lost(chat_id, status=2):
        calls.append(('alert', chat_id))

    fake_menu_chats = SimpleNamespace(notify_chat_lost=notify_chat_lost)
    monkeypatch.setattr(utils, 'leave_chat', leave_chat)
    monkeypatch.setattr(inner.utils, 'activate_or_deactivate_all_subs', activate_or_deactivate_all_subs)
    monkeypatch.setitem(sys.modules, 'src.command.menu_chats', fake_menu_chats)
    monkeypatch.setattr(src.command, 'menu_chats', fake_menu_chats, raising=False)
    return calls


def failing(error):
    @command_gatekeeper(only_manager=False)
    async def handle(event, *_, **__):
        raise error

    return handle


@pytest.mark.parametrize('error', [BadRequestError(None, 'TOPIC_CLOSED'), TopicDeletedError(None),
                                   BadRequestError(None, 'TOPIC_ID_INVALID')])
def test_topic_error_in_a_group_does_not_leave(run, bot, no_leaving, error):
    group = channel(GROUP_BARE)
    event, answered = message(bot, user(OWNER), '/test', group)
    call(run, failing(error), event)
    assert no_leaving == []
    assert bot.sent == [(GROUP_ID, EN['menu_err_topic_unavailable'], {})]  # to General

    event, answered = callback(bot, user(OWNER), 'm:h', group)
    call(run, failing(error), event)
    assert no_leaving == [] and answered == [(EN['menu_err_topic_unavailable'], True)]


def test_blocked_pauses_and_alerts_without_leaving(run, bot, no_leaving):
    event, _ = message(bot, user(OWNER), '/test', channel(GROUP_BARE))
    call(run, failing(ChatWriteForbiddenError(None)), event)
    assert no_leaving == [('pause', GROUP_ID), ('alert', GROUP_ID)]


@pytest.fixture
def remote_field(monkeypatch):
    got = []

    async def handle(event, text, p, *, lang, chat_id):
        got.append((chat_id, text, p.arg))

    monkeypatch.setitem(ui.FIELDS, 'zg', ui.Field(handle, 'menu_in_title', '', False, False, False))
    return got


@pytest.mark.parametrize('sender, allowed', [(OWNER, True), (MEMBER, False)])
def test_pending_reply_with_tail_passes_the_remote_check(run, bot, remote_field, sender, allowed):
    key = (sender, 500)
    ui.PENDING[key] = ui.Pending('zg', sender, 3, f'%{GROUP_BARE}', None, 1)
    ui.PENDING_DM[sender] = key
    event, answered = message(bot, user(sender), 'New title',
                              reply_to=types.MessageReplyHeader(reply_to_msg_id=500))
    assert ui._pending_match(event)
    assert event.pattern_match.group('target') == str(GROUP_BARE)
    call(run, ui.on_pending_input, event)
    assert sender not in ui.PENDING_DM
    if allowed:
        assert remote_field == [(GROUP_ID, 'New title', 3)]
        assert key not in ui.PENDING and bot.deleted == [(sender, 500)] and answered == ['<deleted>']
    else:
        assert remote_field == [] and key in ui.PENDING  # refused before the field ran: still pending
        assert answered == [EN['permission_denied_not_chat_admin']]
        # but plain DM texts are not taken for this prompt anymore, an explicit reply still is
        assert not ui._pending_match(message(bot, user(sender), 'just chatting')[0])


def test_privileged_manager_is_registered_too(run, bot, handler, seen, monkeypatch):
    monkeypatch.setattr(env, 'MANAGER_PRIVILEGED', True)
    inner.chats._touched.pop((MANAGER, GROUP_ID), None)
    event, answered = callback(bot, user(MANAGER), 'm:h', channel(GROUP_BARE))  # not even a member
    call(run, handler, event)
    assert seen == [GROUP_ID] and answered == []
    assert (MANAGER, GROUP_ID) in inner.chats._touched


def service(peer, action, update=types.UpdateNewMessage):
    msg = types.MessageService(id=next(_ids), peer_id=peer, date=None, action=action, from_id=types.PeerUser(OWNER))
    return update(message=msg, pts=1, pts_count=1)


def test_requested_peer_and_topic_filters():
    shared = types.MessageActionRequestedPeerSentMe(
        button_id=12, peers=[types.RequestedPeerChannel(channel_id=CHANNEL_BARE, title='C', username=None)])
    event = utils.RequestedPeerAction.build(service(types.PeerUser(OWNER), shared))
    assert event.action_message.action is shared and event.chat_id == OWNER
    assert utils.RequestedPeerAction.build(service(types.PeerUser(OWNER), types.MessageActionChatJoinedByLink(1))) is None

    group = types.PeerChannel(GROUP_BARE)
    created = types.MessageActionTopicCreate(title='News', icon_color=0)
    edited = types.MessageActionTopicEdit(closed=True)
    for action in (created, edited):
        event = utils.TopicAction.build(service(group, action, types.UpdateNewChannelMessage))
        assert event.action_message.action is action and event.chat_id == GROUP_ID
    assert utils.TopicAction.build(service(group, shared, types.UpdateNewChannelMessage)) is None
    assert utils.RequestedPeerAction.build(service(group, created, types.UpdateNewChannelMessage)) is None


def test_callback_on_an_inline_message_is_dropped(run, bot, handler, seen):
    # telethon makes the chat of a message sent "via @bot" up from its id: here the DM of an old (32-bit) account
    # of an approved user, pressed by MEMBER
    victim = 123456789
    run(db.User.update_or_create(defaults={'state': 1, 'lang': 'null'}, id=victim))
    mid = types.InputBotInlineMessageID(dc_id=2, id=struct.unpack('<q', struct.pack('<ii', 5, victim))[0],
                                        access_hash=0)
    update = types.UpdateInlineBotCallbackQuery(query_id=1, user_id=MEMBER, msg_id=mid, chat_instance=0,
                                                data=b'm:h')
    event = events.CallbackQuery.build(update)
    event._entities = {MEMBER: user(MEMBER)}
    event._set_client(bot)
    assert event.chat_id == victim and event.via_inline
    call(run, handler, event)
    assert seen == []


@pytest.mark.parametrize('mode', [0, 1])
def test_post_in_a_channel_is_never_refused_in_public(run, bot, handler, seen, multiuser, mode):
    multiuser(mode)
    chan = channel(CHANNEL_BARE, broadcast=True)
    event, answered = message(bot, chan, '/menu', chan)
    event.message.post = event._broadcast = True  # a channel post (from_id is the channel here)
    call(run, handler, event)
    assert answered == [] and seen == ([CHANNEL_ID] if mode else [])  # the channel itself is never approved


@pytest.mark.parametrize('on_keyboard', [True, False])
def test_group_callback_must_be_a_button_of_its_message(run, bot, monkeypatch, on_keyboard):
    got = []

    async def op(event, args, page, *, lang, chat_id, tail):
        got.append(chat_id)

    async def get_message():
        button = types.KeyboardInlineButton('Do', types.InlineButtonTypeCallback(b'm:zz' if on_keyboard else b'm:h'))
        return SimpleNamespace(id=50, reply_to=None,
                               reply_markup=types.ReplyInlineMarkup([types.KeyboardInlineButtonRow([button])]))

    monkeypatch.setitem(ui.OPS, 'zz', op)
    event, answered = callback(bot, user(OWNER), 'm:zz', channel(GROUP_BARE))
    event.get_message = get_message
    call(run, ui.callback_menu, event)
    if on_keyboard:
        assert got == [GROUP_ID] and answered == []
    else:  # forged data: any admin could make the bot do what they may not
        assert got == [] and answered == [(EN['action_invalid'], True)]


def test_a_button_unbinds_bare_texts_from_a_prompt(run, bot, handler, remote_field):
    key = (OWNER, 500)
    ui.PENDING[key] = ui.Pending('zg', OWNER, 3, '', None, 1)
    ui.PENDING_DM[OWNER] = key
    event, _ = callback(bot, user(OWNER), 'm:h')
    call(run, handler, event)
    assert OWNER not in ui.PENDING_DM and key in ui.PENDING
    assert not ui._pending_match(message(bot, user(OWNER), 'thanks')[0])  # the user has moved on
    assert ui._pending_match(message(bot, user(OWNER), 'New title',
                                     reply_to=types.MessageReplyHeader(reply_to_msg_id=500))[0])  # a reply still is


def test_former_admin_loses_the_chat_in_the_registry(run, bot, handler, seen):
    run(inner.chats.link_chat(MEMBER, GROUP_ID, 'G', inner.chats.KIND_GROUP))
    event, answered = callback(bot, user(MEMBER), f'm:h%{GROUP_BARE}')
    call(run, handler, event)
    assert seen == [] and answered == [(EN['permission_denied_not_chat_admin'], True)]
    assert not run(inner.chats.ChatLink.filter(user_id=MEMBER, chat_id=GROUP_ID).exists())
