"""The feed card (S9), the mass actions (S10, S11) and the text inputs of the button menu (src/command/menu_subs.py)."""

from types import SimpleNamespace

import pytest
from telethon import events
from telethon.tl import types

from src import db
from src.command import customization, inner, menu_subs, ui
from tests.test_callback_data import BARE, I32, OLD_PATTERNS, PAGE, TAIL, match

USER = 7790000001  # ids unique to this module: the test SQLite DB is shared
GROUP = -1007790000001


@pytest.fixture(scope='module')
def database(run):
    try:
        run(db.init())
        yield
    finally:
        run(db.close())


def in_memory(sub_id=I32, link='https://example.com/feed.xml', **sub_fields):
    """A sub with its user and feed, not saved (sub.user and sub.feed assigned)."""
    user = db.User(id=USER, lang='en', length_limit=1024)
    feed = db.Feed(id=1, title='Feed', link=link)
    sub = db.Sub(id=sub_id, user_id=USER, feed_id=1, **{
        'notify': -100, 'send_mode': -100, 'length_limit': -100, 'link_preview': -100, 'display_author': -100,
        'display_via': -100, 'display_title': -100, 'display_entry_tags': -100, 'style': -100, 'display_media': -100,
        **sub_fields})
    sub.user, sub.feed = user, feed
    return sub


def flat(buttons):
    return [b for row in buttons for b in row]


def data_of(buttons):
    return [b.type.data.decode() for b in flat(buttons) if isinstance(b.type, types.InlineButtonTypeCallback)]


def assert_routable(buttons):
    for b in flat(buttons):
        assert not isinstance(b.type, types.InlineButtonTypeSwitchInline), b.text  # needed /setinline, gone
    for data in data_of(buttons):
        assert len(data.encode()) <= 64, data
        assert 'require_topic' not in data
        assert match(ui.MENU_RE, data) or any(match(p, data) for p in OLD_PATTERNS), data


def test_main_section(run, database):
    sub = in_memory()
    buttons = run(inner.customization.get_customization_buttons(
        sub, lang='en', page=PAGE, tail=TAIL, topic_label='Tech'))
    texts = [[b.text for b in row] for row in buttons]
    assert texts == [
        ['⏸ Pause', '🗑 Unsubscribe'],
        ['📍 Topic: Tech ▸'],
        ['✏️ Title…', '#️⃣ Hashtags…'],
        ['⏱ ↩️' + inner.utils.localized_duration(db.EffectiveOptions.default_interval, 'en'), '↩️🔔 Sound'],  # the user's default: notify=1
        ['🎨 Formatting ▸'],
        ['📨 Latest post', '📋 Feed URL'],
        ['◂ Back'],
    ]  # all options are the defaults: no "use my default" row
    assert data_of(buttons) == [
        f'set={I32},activate|{PAGE}{TAIL}', f'm:us={I32}|{PAGE}{TAIL}', f'm:tp={I32}|{PAGE}{TAIL}',
        f'm:in=t,{I32}|{PAGE}{TAIL}', f'm:in=h,{I32}|{PAGE}{TAIL}', f'set={I32},interval|{PAGE}{TAIL}',
        f'set={I32},notify|{PAGE}{TAIL}', f'set={I32},fmt|{PAGE}{TAIL}', f'm:sm={I32}{TAIL}', f'get_set_page|{PAGE}{TAIL}',
    ]
    assert buttons[0][1].style.bg_danger
    copy = buttons[5][1]
    assert isinstance(copy.type, types.InlineButtonTypeCopy) and copy.type.copy_text == sub.feed.link
    assert_routable(buttons)


def test_main_section_paused_customized_not_forum(run, database):
    sub = in_memory(state=0, interval=30, notify=1, link='https://example.com/' + 'x' * 250)
    buttons = run(inner.customization.get_customization_buttons(sub, lang='en', page=2))
    texts = [b.text for b in flat(buttons)]
    assert buttons[0][0].text == '▶️ Resume' and buttons[0][0].style.bg_success
    assert not any(t.startswith('📍') for t in texts)  # not a forum: no topic row
    assert '⏱ 30 min' in texts and '🔔 Sound' in texts
    assert '↩️Use my default' in texts  # not all defaults
    assert texts[-2:] == ['📨 Latest post', '◂ Back']  # no copy button: the URL is too long to copy
    assert_routable(buttons)


def test_format_section(run, database):
    sub = in_memory(send_mode=0)
    buttons = run(inner.customization.get_customization_buttons(
        sub, lang='en', page=PAGE, tail=TAIL, section='fmt'))
    texts = [b.text for b in flat(buttons)]
    assert texts[0].startswith('Send mode: ') and '↩️' not in texts[0]
    assert texts[1] == 'Length limit (auto mode only): ↩️1024'  # the user's value, not -100
    assert len(buttons[-2]) == 2  # link preview | style
    assert data_of(buttons)[-1] == f'set={I32}|{PAGE}{TAIL}'  # back to the main section
    assert not any(d.startswith('m:') for d in data_of(buttons))
    assert_routable(buttons)


def test_user_defaults_card(run, database):
    user = db.User(id=GROUP, lang='en', length_limit=0)
    buttons = run(inner.customization.get_customization_buttons(user, lang='en', tail=f'%{BARE}'))
    data = data_of(buttons)
    assert data[0] == f'reset_all_confirm%{BARE}' and data[-1] == f'm:ma%{BARE}'  # back to "all feeds at once"
    assert f'set_default=interval%{BARE}' in data and f'set_default=length_limit%{BARE}' in data
    assert 'Length limit (auto mode only): Unlimited' in [b.text for b in flat(buttons)]
    assert not any(d.startswith('m:in') for d in data)
    assert_routable(buttons)


def test_interval_and_length_limit_screens(run, database):
    sub = in_memory()
    buttons = run(inner.customization.get_set_interval_buttons(sub, lang='en', page=PAGE, tail=TAIL))
    assert f'm:in=i,{I32}|{PAGE}{TAIL}' in data_of(buttons)  # was a switch_inline to /set_interval
    assert data_of(buttons)[-1] == f'set={I32}|{PAGE}{TAIL}'
    assert_routable(buttons)
    user_buttons = run(inner.customization.get_set_interval_buttons(sub.user, lang='en', tail=TAIL))
    assert f'm:in=i,0|1{TAIL}' in data_of(user_buttons)
    assert_routable(user_buttons)
    buttons = run(inner.customization.get_set_length_limit_buttons(sub, lang='en', page=PAGE, tail=TAIL))
    assert data_of(buttons)[-1] == f'set={I32},fmt|{PAGE}{TAIL}'  # back to the formatting section
    assert_routable(buttons)


def test_sub_info_escapes_and_shows_the_topic(run, database):
    sub = in_memory(title='<Mine> & co', tags='it news')
    sub.feed.title = 'A <b>'
    info = run(inner.customization.get_sub_info(sub, 'en', topic_label='R&D <1>'))
    assert 'A &lt;b&gt;' in info and '&lt;Mine&gt; &amp; co' in info and '#it #news' in info
    assert info.endswith('📍 Topic: R&amp;D &lt;1&gt;')
    assert '📍' not in run(inner.customization.get_sub_info(sub, 'en'))


def test_card_hides_the_password_of_a_feed(run, database):
    # the card may be shown in a group: everybody there would get the Basic-auth password of the feed
    sub = in_memory(link='https://reader:s3cret@example.com/private.xml')
    info = run(inner.customization.get_sub_info(sub, 'en'))
    assert 's3cret' not in info and 'reader:***@example.com' in info
    buttons = run(inner.customization.get_customization_buttons(sub, lang='en', page=PAGE, tail=TAIL))
    assert not any(isinstance(b.type, types.InlineButtonTypeCopy) for b in flat(buttons))


def test_render_sub_card_sections(run, database):
    sub = in_memory()  # a DM: never a forum, no request to Telegram
    text, buttons = run(customization.render_sub_card(sub, lang='en', page=1, tail='', notice='<b>Hi</b>'))
    assert text.startswith('<b>Hi</b>\n\n') and '↩️ means' not in text
    assert buttons[0][0].text == '⏸ Pause'
    text, buttons = run(customization.render_sub_card(sub, lang='en', page=1, tail='', section='fmt'))
    assert '↩️ means' in text and buttons[0][0].text.startswith('Send mode')


def test_format_actions():
    assert 'fmt' in customization.FORMAT_ACTIONS and 'length_limit' in customization.FORMAT_ACTIONS
    assert not {'interval', 'notify', 'activate'} & customization.FORMAT_ACTIONS
    assert customization.FORMAT_ACTIONS - {'fmt', 'length_limit'} <= inner.customization.SUB_OPTIONS_EXHAUSTIVE_VALUES.keys()


# ------------------------------------------------------------------ handlers on the DB


@pytest.fixture(scope='module')
def rows(run, database):
    async def create():
        await db.User.get_or_create(id=USER, defaults={'lang': 'en'})
        await db.User.get_or_create(id=GROUP, defaults={'lang': 'en'})
        feed, _ = await db.Feed.get_or_create(link='https://example.com/sub-card.xml', defaults={'title': 'Card'})
        sub, _ = await db.Sub.get_or_create(user_id=USER, feed=feed)
        group_sub, _ = await db.Sub.get_or_create(user_id=GROUP, feed=feed, defaults={'message_thread_id': 55})
        return sub, group_sub

    return run(create())


def callback(data, calls, chat_id=USER):
    peer = types.PeerUser(chat_id)
    event = events.CallbackQuery.Event(types.UpdateBotCallbackQuery(
        query_id=1, user_id=chat_id, peer=peer, msg_id=5, chat_instance=0, data=data.encode()), peer, 5)

    async def answer(message=None, alert=False, **_):
        calls.append(('answer', message, alert))

    async def edit(text, buttons=None, **_):
        calls.append(('edit', text, buttons))

    event.answer, event.edit = answer, edit
    return event


def test_callback_set_sections_and_legacy_require_topic(run, rows):
    sub, _ = rows
    calls = []
    run(customization.callback_set.__wrapped__(callback(f'set={sub.id},fmt|2', calls), False, lang='en', chat_id=USER))
    (_, text, buttons), = calls
    assert '↩️ means' in text and data_of(buttons)[-1] == f'set={sub.id}|2'
    calls.clear()
    run(customization.callback_set.__wrapped__(
        callback(f'set={sub.id},require_topic|2', calls), False, lang='en', chat_id=USER))
    (_, text, buttons), = calls
    assert buttons[0][0].text == '⏸ Pause'  # the main section, nothing toggled
    assert not run(db.Sub.get(id=sub.id)).require_topic
    calls.clear()
    run(customization.callback_set.__wrapped__(
        callback(f'set={sub.id},style|2', calls), False, lang='en', chat_id=USER))
    assert calls[0][2][0][0].text.startswith('Send mode')  # a formatting option keeps the formatting section


def message(raw_text, calls, chat_id=USER):
    async def respond(text, **kwargs):
        calls.append(text)

    return SimpleNamespace(raw_text=raw_text, chat_id=chat_id, is_private=True, is_group=False, respond=respond)


def test_set_topic_command_checks_the_topic(run, rows, monkeypatch):
    _, group_sub = rows

    async def get_chat(_):
        return SimpleNamespace(forum=True)

    async def validate_topic(_chat, tid):
        if tid != 77:
            raise inner.chats.TopicInvalid(tid)
        return inner.chats.TOPIC_OPEN

    monkeypatch.setattr(inner.chats, 'get_chat', get_chat)
    monkeypatch.setattr(inner.chats, 'validate_topic', validate_topic)
    set_topic = customization.cmd_set_topic.__wrapped__

    def topic():
        return run(db.Sub.get(id=group_sub.id)).message_thread_id

    calls = []
    run(set_topic(message(f'/set_topic {group_sub.id} 99', calls), lang='en', chat_id=GROUP))
    assert calls == ['⚠️ This is not a topic of this chat.'] and topic() == 55  # unchanged
    for bad in ('-5', 'abc', '2147483648'):
        run(set_topic(message(f'/set_topic {group_sub.id} {bad}', calls), lang='en', chat_id=GROUP))
        assert 'Command usage' in calls[-1] and topic() == 55, bad
    run(set_topic(message(f'/set_topic {group_sub.id} 77', calls), lang='en', chat_id=GROUP))
    assert topic() == 77
    run(set_topic(message(f'/set_topic {group_sub.id} 1', calls), lang='en', chat_id=GROUP))
    assert topic() is None  # 0 and 1 mean General
    run(set_topic(message(f'/set_topic {group_sub.id}', calls), lang='en', chat_id=GROUP))
    assert 'Command usage' in calls[-1]  # no id and no topic: nothing to reset
    run(set_topic(message(f'/set_topic {group_sub.id} 77', calls), lang='en', chat_id=GROUP))
    run(set_topic(message(f'/set_topic {group_sub.id}', calls), lang='en', chat_id=GROUP))
    assert topic() is None and 'Command usage' not in calls[-1]  # no id resets the topic, as upstream did

    set_default = customization.cmd_set_default_topic.__wrapped__
    run(set_default(message('/set_default_topic 99', calls), lang='en', chat_id=GROUP))
    assert calls[-1] == '⚠️ This is not a topic of this chat.'
    run(set_default(message('/set_default_topic 77', calls), lang='en', chat_id=GROUP))
    assert run(db.User.get(id=GROUP)).default_message_thread_id == 77
    run(set_default(message('/set_default_topic 0', calls), lang='en', chat_id=GROUP))
    assert run(db.User.get(id=GROUP)).default_message_thread_id is None


def test_mass_screen(run, rows):
    text, buttons = run(menu_subs.mass_screen(USER, lang='en', tail=''))
    assert text == '🧰 <b>All feeds at once</b> · feeds: 1'
    data = data_of(buttons)
    assert data == ['set_default', 'set_default=interval', 'get_deactivate_page|1', 'get_activate_page|1',
                    'reset_all_confirm', 'm:ex', 'm:im', 'm:ua', 'm:h']  # a DM: no "all feeds into one topic"
    assert_routable(buttons)


def test_interval_input_validation(run, rows):
    sub, _ = rows
    p = ui.Pending('i', USER, sub.id, '', None, 1)
    handler = ui.FIELDS['i'].handler
    assert run(handler(None, 'soon', p, lang='en', chat_id=USER)) == '⚠️ A whole number is needed.'
    assert run(handler(None, '-5', p, lang='en', chat_id=USER)) == '⚠️ A whole number is needed.'
    assert 'must be greater' in run(handler(None, '0', p, lang='en', chat_id=USER))
    assert run(handler(None, '40000', p, lang='en', chat_id=USER)) == '⚠️ The value is out of range.'
    assert run(db.Sub.get(id=sub.id)).interval is None  # nothing saved
    other = ui.Pending('i', USER, I32, '', None, 1)  # not a sub of this chat
    assert run(handler(None, '60', other, lang='en', chat_id=USER)) == 'Subscription not exist'


def test_opml_input_needs_an_opml_file(run):
    handler = ui.FIELDS['opml'].handler
    assert ui.FIELDS['opml'].files and not ui.FIELDS['t'].files
    p = ui.Pending('opml', USER, 0, '', None, 1)
    for file in (None, SimpleNamespace(name='feeds.xml'), SimpleNamespace(name=None)):
        event = SimpleNamespace(message=SimpleNamespace(file=file))
        assert run(handler(event, '', p, lang='en', chat_id=USER)) == '⚠️ A file with the .opml extension is needed.'


def test_unsubscribe_ask_then_yes(run, database):
    async def create():
        await db.User.get_or_create(id=USER, defaults={'lang': 'en'})
        feed, _ = await db.Feed.get_or_create(link='https://example.com/unsub.xml', defaults={'title': 'Gone <soon>'})
        return (await db.Sub.get_or_create(user_id=USER, feed=feed))[0]

    sub = run(create())
    calls = []
    run(menu_subs.op_unsub_ask(callback(f'm:us={sub.id}|3', calls), [str(sub.id)], 3, lang='en', chat_id=USER, tail=''))
    (_, text, buttons), = calls
    assert '“Gone &lt;soon&gt;”' in text
    assert data_of(buttons) == [f'm:uy={sub.id}|3', f'set={sub.id}|3'] and buttons[0][0].style.bg_danger
    calls.clear()
    run(menu_subs.op_unsub_yes(callback(f'm:uy={sub.id}|3', calls), [str(sub.id)], 3, lang='en', chat_id=USER, tail=''))
    assert calls[0] == ('answer', '✅ Done', False)  # the toast before the edit
    assert calls[1][0] == 'edit'
    assert run(db.Sub.get_or_none(id=sub.id)) is None
    calls.clear()
    run(menu_subs.op_unsub_yes(callback(f'm:uy={sub.id}|3', calls), [str(sub.id)], 3, lang='en', chat_id=USER, tail=''))
    assert calls == [('answer', 'Subscription not exist', True)]  # a double tap
