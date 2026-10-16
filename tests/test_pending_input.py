"""Text input of the button menu (src/command/ui.py): which messages answer a prompt, stale prompts, retries."""

from functools import partial
from types import SimpleNamespace

import pytest
from cachetools import LRUCache, TTLCache
from telethon import events
from telethon.errors import RPCError
from telethon.tl import types

from src import env
from src.command import ui
from src.command.utils import NewFileMessage
from src.i18n import i18n

BOT = 7130000000
USER, OTHER = 7130000001, 7130000002
GROUP = -1007130000101
PROMPT = 900
TAIL = '%7130000102'


@pytest.fixture(autouse=True)
def caches(monkeypatch):
    monkeypatch.setattr(ui, 'PENDING', TTLCache(maxsize=64, ttl=600))
    monkeypatch.setattr(ui, 'PENDING_DM', TTLCache(maxsize=64, ttl=600))
    monkeypatch.setattr(ui, 'ASKED', LRUCache(maxsize=64))
    monkeypatch.setattr(env, 'bot_id', BOT)
    for code, url_ok, files in (('zt', False, False), ('zu', True, False), ('zf', False, True)):
        monkeypatch.setitem(ui.FIELDS, code, ui.Field(None, 'menu_in_title', '', False, url_ok, files))


def pend(field='zt', chat=USER, sender=USER, tail=''):
    key = (chat, PROMPT)
    ui.PENDING[key] = ui.Pending(field, sender, 0, tail, None, 1)
    if chat > 0:
        ui.PENDING_DM[sender] = key
    return key


def msg(text='hello', chat=USER, sender=USER, reply_to=None, document=None, reply=None):
    """Just what the filters use of a NewMessage event; `reply` is what get_reply_message() returns (or raises)."""
    header = types.MessageReplyHeader(reply_to_msg_id=reply_to) if isinstance(reply_to, int) else reply_to

    async def get_reply_message():
        if isinstance(reply, Exception):
            raise reply
        return reply

    return SimpleNamespace(raw_text=text, chat_id=chat, sender_id=sender, is_private=chat > 0,
                           is_reply=header is not None,
                           reply_to_msg_id=header.reply_to_msg_id if header is not None else None,
                           message=SimpleNamespace(document=document, reply_to=header),
                           get_reply_message=get_reply_message)


def test_reply_by_the_same_sender():
    key = pend()
    e = msg(reply_to=PROMPT)
    assert ui._pending_match(e)
    assert e.pending_key == key and e.pattern_match is None


def test_reply_by_another_sender():
    pend(chat=GROUP, sender=USER)
    assert not ui._pending_match(msg(chat=GROUP, sender=OTHER, reply_to=PROMPT))
    assert ui._pending_match(msg(chat=GROUP, sender=USER, reply_to=PROMPT))


@pytest.mark.parametrize('field, text, expected', [
    ('zt', 'My title', True),
    ('zt', 'https://example.com/feed', False),  # a link meant for a preview, not for the title
    ('zu', '  HTTPS://example.com/feed', True),
    ('zt', '/list', False),
    ('zu', '/sub https://example.com', False),
    ('zt', '✖️ Cancel', False),  # the cancel key of a reply keyboard
    ('zt', '   ', False),
    ('zt', 'habr.com', False),  # a bare domain opens a preview too
    ('zt', 'Habr.com news', True),
    ('zu', 'habr.com', True),
])
def test_dm_without_reply(field, text, expected):
    key = pend(field)
    e = msg(text)
    assert ui._pending_match(e) is expected
    if expected:
        assert e.pending_key == key


def test_dm_reply_to_another_message_is_not_an_answer():
    pend()
    assert not ui._pending_match(msg(reply_to=PROMPT + 1))
    # a reply to a message of another chat that has the id of the prompt
    elsewhere = types.MessageReplyHeader(reply_to_msg_id=PROMPT, reply_to_peer_id=types.PeerChannel(1))
    assert not ui._pending_match(msg(reply_to=elsewhere))


def test_group_without_reply():
    pend(chat=GROUP)
    ui.PENDING_DM[USER] = (GROUP, PROMPT)  # never set for a group, and never used there
    assert not ui._pending_match(msg(chat=GROUP))
    # a plain message in a forum topic points to the topic root, not to the prompt
    topic = types.MessageReplyHeader(forum_topic=True, reply_to_msg_id=PROMPT + 1)
    assert not ui._pending_match(msg(chat=GROUP, reply_to=topic))
    inside = types.MessageReplyHeader(forum_topic=True, reply_to_msg_id=PROMPT, reply_to_top_id=PROMPT + 1)
    assert ui._pending_match(msg(chat=GROUP, reply_to=inside))


def test_documents():
    pend('zf')
    assert ui._pending_match(msg('', reply_to=PROMPT, document=object()))
    pend('zt')
    assert not ui._pending_match(msg('', reply_to=PROMPT, document=object()))
    assert ui._pending_match(msg('caption', reply_to=PROMPT))


def test_tail_becomes_the_target():
    pend(tail=TAIL)
    e = msg(reply_to=PROMPT)
    assert ui._pending_match(e)
    assert e.pattern_match.group('target') == '7130000102'


OLD_IMPORT_PROMPT = i18n['en']['send_opml_prompt']
NO_FETCH = AssertionError('a group reply must not be fetched')


def prompt_message(markup=types.ReplyKeyboardForceReply(), sender=BOT, msg_id=PROMPT, text='Send the title'):
    return SimpleNamespace(id=msg_id, sender_id=sender, reply_markup=markup, raw_text=text)


@pytest.mark.parametrize('text, reply, expected', [
    ('https://example.com', prompt_message(), True),  # in a DM a stale prompt never subscribes the DM
    ('hello', prompt_message(), True),  # a prompt from before a restart: only the menu sends ForceReply to a DM
    ('/start', prompt_message(), False),
    ('hello', prompt_message(markup=None), False),  # a reply to any other post of the bot
    ('hello', prompt_message(sender=USER), False),
    ('hello', None, False),
    ('hello', RPCError(None, 'CHANNEL_PRIVATE'), False),  # raised in a filter, it would drop the whole update
])
async def test_stale_prompt_in_a_dm(text, reply, expected):
    assert await ui._stale_match(msg(text, reply_to=PROMPT, reply=reply)) is expected


async def test_stale_prompt_of_this_process_in_a_dm_is_not_fetched():
    ui.ASKED[(USER, PROMPT)] = True
    assert await ui._stale_match(msg(reply_to=PROMPT, reply=NO_FETCH))


@pytest.mark.parametrize('text, document, asked, expected', [
    ('hello', None, True, True),  # an expired menu prompt
    ('', object(), True, True),  # a file for an expired menu prompt
    ('https://example.com', None, True, False),  # goes to ReplyMessage -> cmd_sub of that group
    ('habr.com', None, False, False),  # a live prompt of the old /sub, or a menu prompt from before a restart
    ('', object(), False, False),  # the live prompt of the old /import: NewFileMessage imports it into the group
])
async def test_stale_prompt_in_a_group(text, document, asked, expected):
    if asked:
        ui.ASKED[(GROUP, PROMPT)] = True
    e = msg(text, chat=GROUP, reply_to=PROMPT, document=document, reply=NO_FETCH)
    assert await ui._stale_match(e) is expected


async def test_opml_answer_to_the_old_import_prompt_reaches_the_import(monkeypatch):
    """A real telethon event: the OPML file answering /import of a group goes past PendingReply and StalePrompt."""
    doc = types.Document(id=1, access_hash=1, file_reference=b'', date=None, mime_type='text/xml', size=10, dc_id=1,
                         attributes=[types.DocumentAttributeFilename('feeds.opml')])
    message = types.Message(id=PROMPT + 1, peer_id=types.PeerChannel(7130000101), date=None, message='',
                            from_id=types.PeerUser(USER), media=types.MessageMediaDocument(document=doc),
                            reply_to=types.MessageReplyHeader(reply_to_msg_id=PROMPT))
    event = events.NewMessage.Event(message)
    event._entities = {}
    event._set_client(SimpleNamespace(_self_id=BOT, _mb_entity_cache={}))

    async def get_reply_message():
        return prompt_message(markup=types.ReplyKeyboardForceReply(single_use=True), text=OLD_IMPORT_PROMPT)

    event.message.get_reply_message = get_reply_message
    builder = NewFileMessage(pattern=r'.*?', filename_pattern=r'^.*\.opml$')
    builder.resolved = True
    assert builder.filter(event)  # opml_import (registered after StalePrompt) takes it
    assert not ui._pending_match(event)
    assert await ui._stale_match(event) is False


async def test_pending_prompt_is_not_stale():
    ui.ASKED[pend()] = True
    assert not await ui._stale_match(msg(reply_to=PROMPT, reply=prompt_message()))


async def test_plain_message_in_a_topic_is_not_stale():
    topic = types.MessageReplyHeader(forum_topic=True, reply_to_msg_id=PROMPT)
    assert not await ui._stale_match(msg(chat=GROUP, reply_to=topic, reply=prompt_message()))


class FakeBot:
    def __init__(self):
        self.sent, self.deleted = [], []
        self.anonymous = False  # whether the user is an anonymous admin of the group

    async def get_input_entity(self, peer):
        return peer

    async def __call__(self, request):  # GetParticipantRequest of ui._is_anonymous
        rights = types.ChatAdminRights(anonymous=self.anonymous)
        participant = types.ChannelParticipantAdmin(USER, promoted_by=1, date=None, admin_rights=rights)
        return types.channels.ChannelParticipant(participant=participant, chats=[], users=[])

    async def send_message(self, entity, message, **kwargs):
        self.sent.append((entity, message, kwargs))
        return SimpleNamespace(id=PROMPT)

    async def delete_messages(self, entity, ids, **_):
        self.deleted.append((entity, ids))


@pytest.fixture
def bot(monkeypatch):
    fake = FakeBot()
    monkeypatch.setattr(env, 'bot', fake)
    # on_pending_input without the gatekeeper (tests/test_gatekeeper_matrix.py runs it with one)
    monkeypatch.setattr(ui, '_answer_pending', partial(ui._answer_pending.__wrapped__, lang='en', chat_id=USER))
    return fake


def answer_event(key, text='42'):
    replies, deleted = [], []

    async def reply(message, **_):
        replies.append(message)

    async def delete():
        deleted.append(True)

    return SimpleNamespace(pending_key=key, sender_id=USER, chat_id=key[0], raw_text=text, reply=reply,
                           delete=delete), replies, deleted


@pytest.mark.parametrize('error', ['⚠️ A whole number is needed.', None])
async def test_on_pending_input(bot, monkeypatch, error):
    got = []

    async def handle(event, text, p, *, lang, chat_id):
        got.append((text, chat_id))
        return error

    monkeypatch.setitem(ui.FIELDS, 'zn', ui.Field(handle, 'menu_in_interval', '', False, False, False))
    key = pend('zn')
    event, replies, deleted = answer_event(key, ' 42 ')
    await ui.on_pending_input(event)
    assert got == [('42', USER)]
    if error:  # the prompt stays open for another try
        assert ui.PENDING[key].field == 'zn' and ui.PENDING_DM[USER] == key
        assert replies == [error] and bot.deleted == [] and deleted == []
    else:
        assert key not in ui.PENDING and USER not in ui.PENDING_DM
        assert bot.deleted == [(USER, PROMPT)] and deleted == [True]


async def test_on_pending_input_keeps_a_newer_dm_prompt(bot, monkeypatch):
    async def handle(*_, **__):
        return None

    monkeypatch.setitem(ui.FIELDS, 'zn', ui.Field(handle, 'menu_in_interval', '', False, False, False))
    old = pend('zn')
    ui.PENDING_DM[USER] = (USER, PROMPT + 5)  # the user opened another prompt meanwhile
    event, _, _ = answer_event(old)
    await ui.on_pending_input(event)
    assert ui.PENDING_DM[USER] == (USER, PROMPT + 5)


async def test_admin_field_needs_a_manager(bot, monkeypatch):
    got = []

    async def handle(*_, **__):
        got.append(True)

    monkeypatch.setitem(ui.FIELDS, 'za', ui.Field(handle, 'menu_in_option', '', True, False, False))
    monkeypatch.setattr(env, 'MANAGER', {OTHER})
    event, _, _ = answer_event(pend('za'))
    await ui.on_pending_input(event)
    assert got == []


def callback_event(chat, sender=USER, card=None):
    """A CallbackQuery event of a chat, with the menu card it was pressed on."""
    peer = types.PeerUser(chat) if chat > 0 else types.PeerChannel(int(str(chat)[4:]))
    query = types.UpdateBotCallbackQuery(query_id=1, user_id=sender, peer=peer, msg_id=77, chat_instance=0)
    event = events.CallbackQuery.Event(query, peer, 77)
    event._broadcast = False  # a group, not a channel
    answered = []

    async def answer(*args, **_):
        answered.append(args)

    async def get_message():
        return card

    async def get_sender():
        return types.User(id=sender, first_name='Ann <b>')

    event.answer, event.get_message, event.get_sender = answer, get_message, get_sender
    return event, answered


async def test_ask_input_in_a_dm(bot):
    event, answered = callback_event(USER, card=SimpleNamespace(id=77, reply_to=None))
    await ui.ask_input(event, 'zu', 5, lang='en', chat_id=-1007130000102, tail=TAIL, page=3)
    (to, text, kwargs), = bot.sent
    assert to == USER and kwargs['reply_to'] is None and kwargs['parse_mode'] == 'html'
    assert isinstance(kwargs['buttons'], types.ReplyKeyboardForceReply)
    assert ui.PENDING[(USER, PROMPT)] == ui.Pending('zu', USER, 5, TAIL, 77, 3)
    assert ui.PENDING_DM[USER] == (USER, PROMPT) and answered == [()]


async def test_ask_input_in_a_forum_topic(bot):
    card = SimpleNamespace(id=77, reply_to=types.MessageReplyHeader(forum_topic=True, reply_to_msg_id=55))
    event, _ = callback_event(GROUP, card=card)
    await ui.ask_input(event, 'zt', 0, lang='en', chat_id=GROUP)
    (to, text, kwargs), = bot.sent
    assert to == GROUP and kwargs['reply_to'] == 55  # the prompt goes to the topic of the card
    assert text.startswith(f'<a href="tg://user?id={USER}">Ann &lt;b&gt;</a>, ')  # selective: mention the user
    assert text.endswith('</i>') and USER not in ui.PENDING_DM
    assert ui.PENDING[(GROUP, PROMPT)].card_msg_id == 77 and (GROUP, PROMPT) in ui.ASKED


async def test_ask_input_never_names_an_anonymous_admin(bot):
    bot.anonymous = True
    event, answered = callback_event(GROUP, card=SimpleNamespace(id=77, reply_to=None))
    await ui.ask_input(event, 'zt', 0, lang='en', chat_id=GROUP)
    assert bot.sent == [] and (GROUP, PROMPT) not in ui.PENDING  # the group learns nothing
    assert answered == [(i18n['en']['menu_input_anonymous'],)]


@pytest.mark.parametrize('reply, expected', [
    (prompt_message(), True),  # the answer to an old /sub prompt in a group
    (prompt_message(markup=None), False),  # a link in reply to any post of the bot no longer subscribes
    (prompt_message(sender=USER), False),
    (None, False),
])
async def test_reply_message_needs_a_prompt(reply, expected):
    from src.command.utils import ReplyMessage

    builder = ReplyMessage(pattern=r'https?://')
    event = msg('https://example.com', chat=GROUP, reply_to=PROMPT, reply=reply)
    assert await builder._ReplyMessage__reply_verify(event) is expected


@pytest.mark.parametrize('card_msg_id, edit_error, edited', [(77, None, True), (77, 'gone', False), (None, None, False)])
async def test_replace_card(monkeypatch, card_msg_id, edit_error, edited):
    from telethon.errors import MessageIdInvalidError

    calls = []

    async def edit_message(chat, msg_id, text, **_):
        calls.append(('edit', chat, msg_id, text))
        if edit_error:
            raise MessageIdInvalidError(None)

    async def respond(text, **kwargs):
        calls.append(('respond', text, kwargs['reply_to']))

    monkeypatch.setattr(env, 'bot', SimpleNamespace(edit_message=edit_message))
    event = SimpleNamespace(chat_id=USER, is_group=False, respond=respond)
    await ui.replace_card(event, ui.Pending('zt', USER, 1, '', card_msg_id, 1), 'Card', None, lang='en')
    saved = '✅ Saved\n\nCard'
    assert calls[-1] == (('edit', USER, 77, saved) if edited else ('respond', saved, None))
