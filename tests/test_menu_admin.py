"""Admin menu (src/command/menu_admin.py) and the helpers it shares with the admin commands (administration.py)."""

import asyncio
import contextvars
import re
from types import SimpleNamespace

import pytest
from telethon import events
from telethon.tl import types

from src import db, env, web
from src.command import administration, inner, menu_admin, ui
from src.i18n import i18n

EN = i18n['en']
MANAGER = 7130000001  # ids unique to this module: the test SQLite DB is shared
APPROVED = 7130000002
BANNED = 7130000003


@pytest.fixture(scope='module')
def database(run):
    try:
        run(db.init())
        yield
    finally:
        run(db.close())


def in_task(run, aw):
    """Run like an event handler: in a task that did not inherit db.init()'s contextvars."""
    async def wrapper():
        return await aw

    return run(env.loop.create_task(wrapper(), context=contextvars.Context()))


@pytest.fixture
def options(run, database, monkeypatch):
    """Options back to the env defaults afterwards; the callbacks write env.MULTIUSER and env.LAZY_MEDIA_VALIDATION."""
    monkeypatch.setattr(env, 'MULTIUSER', env.MULTIUSER)
    monkeypatch.setattr(env, 'LAZY_MEDIA_VALIDATION', env.LAZY_MEDIA_VALIDATION)
    monkeypatch.setattr(env, 'MANAGER', {MANAGER})
    yield db.EffectiveOptions
    for key in menu_admin.OPTION_KEYS:
        in_task(run, db.EffectiveOptions.reset(key))


def callback():
    """A callback of the manager's DM; records the toasts and the screens shown."""
    query = types.UpdateBotCallbackQuery(query_id=1, user_id=MANAGER, peer=types.PeerUser(MANAGER), msg_id=50,
                                         chat_instance=0, data=b'ad:h')
    event = events.CallbackQuery.Event(query, types.PeerUser(MANAGER), 50)
    seen = SimpleNamespace(toasts=[], screens=[])

    async def answer(message=None, *_, alert=False, **__):
        seen.toasts.append((message, alert))

    async def edit(text, *_, buttons=None, **__):
        seen.screens.append((text, buttons))

    event.answer, event.edit = answer, edit
    return event, seen


def call(run, op, *args, page=1):
    event, seen = callback()
    in_task(run, ui.ADMIN_OPS[op](event, [str(a) for a in args], page, lang='en', chat_id=MANAGER, tail=''))
    return seen


def datas(buttons):
    return [b.type.data.decode() for row in buttons for b in row if isinstance(b.type, types.InlineButtonTypeCallback)]


def test_option_keys_are_append_only():
    # the indexes are in buttons already sent: only ever append
    assert menu_admin.OPTION_KEYS == ('default_interval', 'minimal_interval', 'user_sub_limit',
                                      'channel_or_group_sub_limit', 'sub_limit_reached_message', 'multiuser',
                                      'lazy_media_validation')
    assert set(menu_admin.OPTION_KEYS) == set(db.EffectiveOptions.default_options)
    assert tuple(menu_admin.PRESETS) == menu_admin.OPTION_KEYS[:4]


@pytest.mark.parametrize('key, value, ok', [
    ('minimal_interval', 1, True), ('minimal_interval', 0, False), ('default_interval', 4, False),
    ('default_interval', 5, True), ('user_sub_limit', -1, True), ('user_sub_limit', -2, False),
    ('channel_or_group_sub_limit', 0, True), ('multiuser', 1, True), ('multiuser', 5, False),
    ('lazy_media_validation', 0, True), ('default_interval', None, False), ('sub_limit_reached_message', '', True),
])
def test_option_in_range(database, key, value, ok):
    assert db.EffectiveOptions.minimal_interval == 5
    assert administration.option_in_range(key, value) is ok


def test_on_option_set_flushes_active_feeds(run, database, monkeypatch):
    flushed = []

    async def update_interval(feed):
        flushed.append(feed.id)

    monkeypatch.setattr(inner.utils, 'update_interval', update_interval)

    async def scenario():
        active = await db.Feed.create(link='https://example.com/admin-active.xml', title='a', state=1)
        idle = await db.Feed.create(link='https://example.com/admin-idle.xml', title='i', state=0)
        await administration.on_option_set('minimal_interval')
        await asyncio.sleep(0)
        nothing = list(flushed)
        await administration.on_option_set('default_interval')
        await asyncio.sleep(0)  # the update tasks are queued, not awaited
        return active.id, idle.id, nothing

    active, idle, nothing = in_task(run, scenario())
    assert nothing == []
    assert active in flushed and idle not in flushed


def test_set_sub_limit(run, database):
    async def limits():
        got = []
        for n in (-5, 10, 10 ** 6):
            await administration.set_sub_limit(APPROVED, n)
            got.append((await db.User.get(id=APPROVED)).sub_limit)
        return got

    assert in_task(run, limits()) == [-1, 10, 32767]


def test_toggle_access_mode(run, options):
    assert not options.multiuser  # MULTIUSER is not set for the tests: personal
    text, buttons = in_task(run, menu_admin.admin_screen(lang='en'))
    assert 'ad:mu' in datas(buttons) and 'ad:r=5' not in datas(buttons)
    assert EN['menu_admin_overridden'] % 0 not in text
    for data in datas(buttons):
        assert len(data.encode()) <= 64
        assert re.match(ui.ADMIN_RE, data) or data == 'm:h', data

    seen = call(run, 'v', menu_admin.MULTIUSER, 1)
    assert seen.toasts == [(EN['menu_toast_open'], False)]
    assert options.multiuser == 1 and env.MULTIUSER is True
    text, buttons = seen.screens[-1]
    assert EN['menu_admin_access_open'] in text and EN['menu_admin_overridden'] % 0 in text
    assert {'ad:v=5,0', 'ad:r=5'} <= set(datas(buttons))

    seen = call(run, 'r', menu_admin.MULTIUSER)
    assert seen.toasts == [(EN['menu_toast_private'], False)]
    assert options.multiuser == 0 and env.MULTIUSER is False
    assert not in_task(run, db.Option.filter(key='multiuser').exists())


def test_out_of_range_values_are_refused(run, options):
    for args in ((1, 0), (menu_admin.MULTIUSER, 2), (2, -5)):
        seen = call(run, 'v', *args)
        assert seen.toasts == [(EN['menu_err_value_range'], True)] and not seen.screens
    assert (options.minimal_interval, options.multiuser, options.user_sub_limit) == (5, 0, -1)


def test_option_screen(run, options):
    seen = call(run, 'o', 0)
    text, buttons = seen.screens[-1]
    assert EN['menu_admin_default_mark'] in text
    assert 'ad:v=0,10' not in datas(buttons) and 'ad:r=0' not in datas(buttons)  # 10 is the current value
    assert {'ad:v=0,5', 'ad:v=0,180', 'ad:in=o,0', 'ad:h'} <= set(datas(buttons))

    seen = call(run, 'v', 0, 30)
    assert options.default_interval == 30
    text, buttons = call(run, 'o', 0).screens[-1]
    assert EN['menu_admin_default_mark'] not in text and 'ad:r=0' in datas(buttons)


def test_option_field(run, options, monkeypatch):
    cards = []

    async def replace_card(event, p, text, buttons, *, lang):
        cards.append(text)

    monkeypatch.setattr(ui, 'replace_card', replace_card)

    def answer(arg, text):
        p = ui.Pending('o', MANAGER, arg, '', 50, 1)
        return in_task(run, ui.FIELDS['o'].handler(None, text, p, lang='en', chat_id=MANAGER))

    assert answer(0, 'ten') == EN['menu_err_not_int']
    assert answer(0, '3') == EN['menu_err_value_range']  # below the minimal interval
    assert not cards
    assert answer(0, '45') is None and options.default_interval == 45 and len(cards) == 1
    assert answer(4, 'Ask the owner') is None and options.sub_limit_reached_message == 'Ask the owner'
    assert answer(4, '-') is None and options.sub_limit_reached_message == ''


def test_env_screen_shows_env_values_without_secrets(run, options, monkeypatch):
    monkeypatch.setattr(env, 'DATABASE_URL', 'postgres://rsstt:hunter2@db:5432/rsstt')
    monkeypatch.setattr(env, 'R_PROXY', 'socks5://u:pa55@proxy:1080')
    monkeypatch.setattr(env, 'TELEGRAPH_TOKEN', ['tok-one', 'tok-two'])
    in_task(run, options.set('multiuser', 1))  # set in the menu: the env value is still shown

    text, buttons = menu_admin.env_screen(lang='en')
    assert '<code>MULTIUSER</code> = 0' in text
    assert '<code>DATABASE_URL</code> = postgres\n' in text
    assert f"<code>R_PROXY</code> = {EN['menu_env_set']}" in text
    assert '<code>TELEGRAPH_TOKEN</code> = 2' in text
    assert not any(secret in text for secret in ('hunter2', 'pa55', 'tok-'))
    assert datas(buttons) == ['ad:h']


class FakeBot:
    def __init__(self, *entities):
        self.entities = {e.id: e for e in entities}

    async def get_entity(self, peer):
        if peer not in self.entities:
            raise ValueError(peer)
        return self.entities[peer]


def test_users_and_user_card(run, options, monkeypatch):
    monkeypatch.setattr(env, 'bot', FakeBot(types.User(id=APPROVED, first_name='Ann', last_name='Lee')))

    async def setup():
        await db.User.update_or_create(defaults={'state': 1, 'lang': 'en'}, id=APPROVED)
        await db.User.update_or_create(defaults={'state': -1, 'lang': 'en'}, id=BANNED)
        await db.User.update_or_create(defaults={'lang': 'en'}, id=MANAGER)
        user = await db.User.get(id=APPROVED)
        for i in range(2):
            feed = await db.Feed.create(link=f'https://example.com/admin-users-{i}.xml', title='u')
            await db.Sub.create(user=user, feed=feed)

    in_task(run, setup())
    text, buttons = call(run, 'u', page=1).screens[-1]
    assert text == EN['menu_admin_users_html'] % in_task(run, db.User.filter(id__gt=0).count())
    rows = {b.type.data.decode(): b.text for row in buttons for b in row
            if isinstance(b.type, types.InlineButtonTypeCallback)}
    assert rows[f'ad:ui={APPROVED}'] == '✅ Ann Lee · 2'
    assert rows[f'ad:ui={BANNED}'] == f'🚫 {BANNED} · 0'
    assert rows[f'ad:ui={MANAGER}'] == f'👑 {MANAGER} · 0'
    assert datas(buttons)[-1] == 'ad:h'

    _, buttons = call(run, 'ui', APPROVED).screens[-1]
    assert {f'ad:in=sl,{APPROVED},0', 'ad:u|1'} <= set(datas(buttons))
    assert not any(isinstance(b.type, types.InlineButtonTypeSwitchInline) for row in buttons for b in row)
    _, buttons = call(run, 'ui', MANAGER).screens[-1]
    assert datas(buttons) == ['ad:u|1']  # no state buttons for a manager, but a way back


def test_user_card_shows_a_name_as_text(run, options, monkeypatch):
    from telethon.extensions import html

    name = 'Bob <a href="https://phish.example/x">✅ verified</a>'
    monkeypatch.setattr(env, 'bot', FakeBot(types.User(id=BANNED, first_name=name)))
    in_task(run, db.User.update_or_create(defaults={'state': 0, 'lang': 'en'}, id=BANNED))
    text, _ = call(run, 'ui', BANNED).screens[-1]
    plain, entities = html.parse(text)
    assert name in plain and not any(isinstance(e, types.MessageEntityTextUrl) for e in entities)


def test_test_feed(run, database, monkeypatch):
    sent = []

    async def send(chat_id, entry, feed_title, link):
        if entry == 'boom':
            raise RuntimeError(entry)
        sent.append((chat_id, entry, feed_title, link))

    def feed(entries=None, error=None):
        rss_d = None if entries is None else SimpleNamespace(entries=entries, feed=SimpleNamespace(title='T'))

        async def feed_get(url, **_):
            return SimpleNamespace(rss_d=rss_d, error=error, url=url)

        monkeypatch.setattr(web, 'feed_get', feed_get)

    monkeypatch.setattr(administration, '__send', send)
    feed(error=web.WebError(error_name='feed invalid', url='u'))
    assert in_task(run, administration.test_feed(MANAGER, 'https://x.test/f', 'en')) == f"ERROR: {EN['feed_invalid']}"
    feed(entries=[])
    assert in_task(run, administration.test_feed(MANAGER, 'https://x.test/f', 'en')) == EN['action_invalid']
    feed(entries=['boom'])
    assert in_task(run, administration.test_feed(MANAGER, 'https://x.test/f', 'en')) == f"ERROR: {EN['internal_error']}"
    feed(entries=['first', 'second'])
    assert in_task(run, administration.test_feed(MANAGER, 'https://x.test/f', 'en')) is None
    assert sent == [(MANAGER, 'first', 'T', 'https://x.test/f')]
