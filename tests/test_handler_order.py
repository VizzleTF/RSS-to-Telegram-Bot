"""The order of the event handlers (src/entrypoint.py register_handlers, UX spec §13.2): telethon runs them in the
order of registration until one raises StopPropagation, so the order decides which handler gets an update."""

import inspect
from functools import partial
from types import SimpleNamespace

import pytest
from telethon import TelegramClient, events
from telethon.sessions import StringSession
from telethon.tl import types

from src import env
from src.command import customization, menu_chats, menu_home, misc, sub, ui
from src.command.utils import PrivateMessage
from tests.test_shutdown import entrypoint  # noqa: F401 (fixture)

BOT = 7150000001
USER = 7150000002
GROUP = types.PeerChannel(7150000003)


@pytest.fixture
def bot(entrypoint, monkeypatch):  # noqa: F811
    monkeypatch.setattr(env, 'bot_peer', SimpleNamespace(username='rsstt_test_bot'), raising=False)
    monkeypatch.setattr(env, 'bot_id', BOT, raising=False)
    client = TelegramClient(StringSession(), 1, 'x', loop=env.loop)
    entrypoint.register_handlers(client)
    return client


def callbacks(bot):
    return [cb for _, cb in bot._event_builders]


def index(bot, callback, builder_type=None, nth=0):
    found = [
        i for i, (b, cb) in enumerate(bot._event_builders)
        if cb is callback and (builder_type is None or type(b) is builder_type)
    ]
    return found[nth]


def name(callback):
    return (callback.func if isinstance(callback, partial) else callback).__name__


async def first_handler(bot, update):
    """The handler telethon would call first for the update (client/updates.py _dispatch_update), without calling it."""
    built = {}
    for builder, callback in bot._event_builders:
        if type(builder) not in built:
            event = type(builder).build(update, None, BOT)
            if isinstance(event, events.common.EventCommon):
                event._set_client(bot)
            built[type(builder)] = event
        if not (event := built[type(builder)]):
            continue
        if not builder.resolved:
            await builder.resolve(bot)
        passed = builder.filter(event)
        if inspect.isawaitable(passed):
            passed = await passed
        if passed:
            return name(callback)
    return None


def message(text, peer=types.PeerUser(USER)):
    return types.UpdateNewMessage(
        types.Message(id=10, peer_id=peer, date=None, message=text, from_id=types.PeerUser(USER)), 0, 0
    )


def callback_query(data):
    return types.UpdateBotCallbackQuery(
        query_id=1, user_id=USER, peer=types.PeerUser(USER), msg_id=3, chat_instance=0, data=data
    )


def test_order(bot):
    chain = [
        index(bot, menu_chats.on_bot_membership, events.Raw),
        index(bot, menu_chats.on_topic_action),
        index(bot, ui.on_pending_input, ui.PendingReply),
        index(bot, ui.on_stale_reply, ui.StalePrompt),
        index(bot, menu_chats.on_requested_peer),
        index(bot, ui.on_reply_cancel),
        index(bot, menu_home.cmd_menu, nth=0),  # /start g…
        index(bot, menu_chats.cmd_topic_link),  # /start t…
        index(bot, menu_home.cmd_menu, nth=1),  # /menu
        index(bot, sub.cmd_sub, events.NewMessage),  # /add|/sub
        index(bot, menu_home.msg_preview),
        index(bot, sub.cmd_sub, PrivateMessage),
        index(bot, misc.cmd_start, events.NewMessage),
    ]
    assert chain == sorted(chain) and len(set(chain)) == len(chain)
    # the last message handler takes any private message nothing else took
    assert bot._event_builders[-1][1] is menu_home.msg_unknown
    assert type(bot._event_builders[-1][0]) is PrivateMessage
    assert bot._event_builders[0][1] is menu_chats.on_bot_membership


def test_no_dead_callbacks(bot):
    names = {name(cb) for cb in callbacks(bot)}
    assert not names & {'callback_show_default_topic', 'callback_set_default_topic'}
    assert not hasattr(customization, 'callback_show_default_topic')
    for data in (b'show_def_topic', b'set_def_topic=-1', b'set_def_topic=5%+123'):
        assert env.loop.run_until_complete(first_handler(bot, callback_query(data))) is None


def test_message_handlers_stop_the_propagation(bot):
    """Each one is under the gatekeeper (it raises StopPropagation), or msg_unknown would answer as well."""
    for builder, callback in bot._event_builders:
        if isinstance(builder, events.NewMessage) and callback is not ui.on_pending_input:
            func = callback.func if isinstance(callback, partial) else callback
            assert hasattr(func, '__wrapped__'), name(callback)


@pytest.mark.parametrize('text, handler', [
    ('/start g1234567890', 'cmd_menu'),
    ('/start@rsstt_test_bot g1234567890', 'cmd_menu'),
    ('/start t1234567890_45', 'cmd_topic_link'),
    ('/start', 'cmd_start'),
    ('/start whatever', 'cmd_start'),
    ('/menu', 'cmd_menu'),
    ('/menu@rsstt_test_bot -1001234567890', 'cmd_menu'),
    ('/sub https://example.com/feed', 'cmd_sub'),
    ('habr.com', 'msg_preview'),
    ('https://example.com/feed', 'msg_preview'),
    ('https://a.example https://b.example', 'cmd_sub'),
    ('/remove_all', 'cmd_or_callback_unsub_all'),  # the _command_matcher fix: not /remove
    ('/unsub_all', 'cmd_or_callback_unsub_all'),
    ('/remove https://example.com/feed', 'cmd_unsub'),
    ('/set_default', 'cmd_set_default'),
    ('/set', 'cmd_set_or_callback_get_set_page'),
    ('/addx', 'msg_unknown'),  # was /add before the fix
    ('✖️ Cancel', 'on_reply_cancel'),
    ('hello', 'msg_unknown'),
    ('/nope', 'msg_unknown'),
])
def test_routing_in_a_dm(bot, text, handler):
    assert env.loop.run_until_complete(first_handler(bot, message(text))) == handler


@pytest.mark.parametrize('text, handler', [
    ('/menu', 'cmd_menu'),
    ('/start', 'cmd_start'),
    ('/sub https://example.com/feed', 'cmd_sub'),
    ('https://example.com/feed', None),  # links in a group subscribe only as an answer to a prompt
    ('hello', None),
])
def test_routing_in_a_group(bot, text, handler):
    assert env.loop.run_until_complete(first_handler(bot, message(text, GROUP))) == handler


def test_an_answer_to_a_pending_prompt_comes_first(bot):
    key = (USER, 99)
    ui.PENDING[key] = ui.Pending(field='add', sender_id=USER, arg=0, tail='', card_msg_id=None, page=1)
    ui.PENDING_DM[USER] = key
    try:
        # a bare DM message answers the prompt the user was asked last, before the preview takes the link
        assert env.loop.run_until_complete(first_handler(bot, message('habr.com'))) == 'on_pending_input'
        assert env.loop.run_until_complete(first_handler(bot, message('/start'))) == 'cmd_start'
    finally:
        ui.PENDING.pop(key, None)
        ui.PENDING_DM.pop(USER, None)


@pytest.mark.parametrize('data, handler', [
    (b'm:h', 'callback_menu'),
    (b'm:ts=2147483647,2147483647,p|999%+4503599627370495', 'callback_menu'),
    (b'ad:h', 'callback_admin'),
    (b'set=1,fmt|1%1234567890', 'callback_set'),
    (b'unsub_all', 'cmd_or_callback_unsub_all'),
    (b'cancel', 'callback_cancel'),
])
def test_routing_of_callbacks(bot, data, handler):
    assert env.loop.run_until_complete(first_handler(bot, callback_query(data))) == handler


def test_membership_of_the_bot_only(bot):
    def participant(user_id):
        return types.UpdateChannelParticipant(channel_id=1, date=None, actor_id=USER, user_id=user_id, qts=0)

    assert env.loop.run_until_complete(first_handler(bot, participant(BOT))) == 'on_bot_membership'
    assert env.loop.run_until_complete(first_handler(bot, participant(USER))) is None
