"""Callback data of the button menu (src/command/ui.py): 64-byte budget, routing regexes, tails and the router."""

import re
from types import SimpleNamespace

import pytest
from telethon import Button, events
from telethon.errors import MessageNotModifiedError
from telethon.extensions import html
from telethon.tl import types

from src import env
from src.command import ui
from src.command.utils import parse_target, tail_for

I32 = 2147483647  # worst sub / topic id
BARE = 4503599627370495  # worst bare chat id
TAIL = f'%+{BARE}'  # worst tail (a user target, the longest form)
PAGE = 999

# every op of the menu with its longest real arguments
MENU_DATA = [
    ui.cb('h', tail=TAIL),
    ui.cb('a', tail=TAIL),
    ui.cb('s', tail=TAIL),
    ui.cb('rp', tail=TAIL),
    ui.cb('lg', tail=TAIL),
    ui.cb('sm', I32, tail=TAIL),
    ui.cb('x'),
    ui.cb('in', 'opml', I32, tail=TAIL),
    ui.cb('in', 'tp', I32, tail=TAIL),
    ui.cb('in', 'add', 0, tail=TAIL),
    ui.cb('c', page=PAGE),
    ui.cb('pc', 1),
    ui.cb('pg', 1),
    ui.cb('tp', I32, page=PAGE, tail=TAIL),
    ui.cb('tp', 0, tail=TAIL),
    ui.cb('ts', I32, I32, 'p', page=PAGE, tail=TAIL),
    ui.cb('ts', I32, I32, tail=TAIL),
    ui.cb('tn', I32, tail=TAIL),
    ui.cb('tr', I32, tail=TAIL),
    ui.cb('rf', tail=TAIL),
    ui.cb('dt'),
    ui.cb('lt', tail=TAIL),
    ui.cb('l', I32, page=PAGE, tail=TAIL),
    ui.cb('pm', I32, page=PAGE, tail=TAIL),
    ui.cb('mt', page=PAGE, tail=TAIL),
    ui.cb('mt', I32, tail=TAIL),
    ui.cb('dc', tail=TAIL),
    ui.cb('dy', tail=TAIL),
    ui.cb('lv', tail=TAIL),
    ui.cb('rm', BARE),
    ui.cb('us', I32, page=PAGE, tail=TAIL),
    ui.cb('uy', I32, page=PAGE, tail=TAIL),
    ui.cb('ma', tail=TAIL),
    ui.cb('ua', tail=TAIL),
    ui.cb('ex', tail=TAIL),
    ui.cb('im', tail=TAIL),
]
ADMIN_DATA = [
    ui.cb('h', admin=True),
    ui.cb('mu', admin=True),
    ui.cb('v', 6, I32, admin=True),
    ui.cb('v', 2, -1, admin=True),
    ui.cb('o', 3, admin=True),
    ui.cb('r', 6, admin=True),
    ui.cb('u', page=PAGE, admin=True),
    ui.cb('ui', -1000000000000 - BARE, admin=True),
    ui.cb('e', admin=True),
    ui.cb('in', 'sl', -1000000000000 - BARE, 0, admin=True),
    ui.cb('in', 'uq', 0, admin=True),
]
# old callbacks still built by the menu (S9, S8)
OLD_DATA = [f'set={I32},length_limit,default|{PAGE}{TAIL}', f'set={I32},fmt|{PAGE}{TAIL}']

_T = r'(%(?P<target>\+?\d+))?'
OLD_PATTERNS = [  # the callback handlers registered before the menu (src/entrypoint.py)
    r'^del_buttons$', r'^null$', r'^cancel$', r'^get_group_migration_help=[\w_\-]+$', rf'^get_list_page\|\d+{_T}$',
    rf'^unsub=\d+(\|\d+)?{_T}$', rf'^get_unsub_page\|\d+{_T}$', rf'unsub_all{_T}$', rf'^set_lang=[\w_\-]+{_T}$',
    r'^help$', rf'^activate_all_subs{_T}$', rf'^deactivate_all_subs{_T}$', rf'^activate_sub=\d+(\|\d+)?{_T}$',
    rf'^deactivate_sub=\d+(\|\d+)?{_T}$', rf'^get_activate_page\|\d+{_T}$', rf'^get_deactivate_page\|\d+{_T}$',
    rf'^get_set_page\|\d+{_T}$', rf'^set(=\d+(,\w+(,\w+)?)?)?(\|\d+)?{_T}$', rf'^set_default(=\w+(,\w+)?)?{_T}$',
    rf'^reset=\d+(\|\d+)?{_T}$', rf'^reset_all{_T}$', rf'^reset_all_confirm{_T}$',
    rf'^del_subs_title=(\d+-\d+\|)*(\d+-\d+){_T}$', r'^set_user=-?\d+,(-1|0|1)$', r'^reset_sub_limit=-?\d+$',
]


def match(pattern, data):
    """Match like telethon does: a str pattern is compiled to bytes and matched against the raw data."""
    return re.compile(pattern.encode()).match(data.encode())


@pytest.mark.parametrize('data', MENU_DATA + ADMIN_DATA + OLD_DATA)
def test_fits_64_bytes(data):
    assert len(data.encode()) <= 64, data
    Button.inline('x', data)  # telethon raises ValueError over 64 bytes


@pytest.mark.parametrize('data', MENU_DATA)
def test_menu_data_matches_menu_re_only(data):
    assert match(ui.MENU_RE, data), data
    assert not match(ui.ADMIN_RE, data)
    assert not any(match(p, data) for p in OLD_PATTERNS), data


@pytest.mark.parametrize('data', ADMIN_DATA)
def test_admin_data_matches_admin_re_only(data):
    assert match(ui.ADMIN_RE, data), data
    assert not match(ui.MENU_RE, data)
    assert not any(match(p, data) for p in OLD_PATTERNS), data


def test_old_data_still_route_to_set():
    set_re = rf'^set(=\d+(,\w+(,\w+)?)?)?(\|\d+)?{_T}$'
    for data in OLD_DATA:
        assert match(set_re, data), data
        assert not match(ui.MENU_RE, data)


def test_codec_groups():
    m = match(ui.MENU_RE, ui.cb('ts', 12, 0, 'p', page=3, tail='%1234567890'))
    assert (m['op'], m['args'], m['page'], m['target']) == (b'ts', b'12,0,p', b'3', b'1234567890')
    m = match(ui.MENU_RE, 'm:h')
    assert (m['op'], m['args'], m['page'], m['target']) == (b'h', None, None, None)
    assert ui.cb('h', tail='%5', admin=True) == 'ad:h'  # admin data never carries a tail
    for bad in ('m:toolong', 'm:h=' + 'a' * 41, 'm:h|1000', 'm:h%-5', 'ad:h%5', 'm:H', 'xm:h'):
        assert not match(ui.MENU_RE, bad) and not match(ui.ADMIN_RE, bad), bad


def test_tail_round_trip():
    assert tail_for(-1001234567890) == '%1234567890'
    assert tail_for(123) == '%+123'
    with pytest.raises(ValueError):
        tail_for(-123)  # old-fashioned group
    for chat_id in (-1001234567890, -1000000000000 - BARE, 123, BARE):
        target = match(ui.MENU_RE, ui.cb('h', tail=tail_for(chat_id)))['target']
        assert parse_target(target) == chat_id
    assert parse_target(match(ui.MENU_RE, ui.cb('h', tail=f'%{BARE}'))['target']) == -(10**12 + BARE)
    assert parse_target(None) is None and parse_target('-123') is None and parse_target('@chan') == 'chan'


def test_core_ops_registered():
    assert {'x', 'in'} <= ui.OPS.keys()
    assert 'in' in ui.ADMIN_OPS
    with pytest.raises(AssertionError):
        ui.op('x')  # duplicate
    with pytest.raises(AssertionError):
        ui.op('toolong')


def test_grid_drops_empty():
    a, b = Button.inline('a', 'm:h'), Button.inline('b', 'm:x')
    assert ui.grid((a, None), None, (None,), b, [b, a]) == ((a,), (b,), (b, a))


class FakeCallback(SimpleNamespace):
    """Just what the router uses of a CallbackQuery event."""

    async def answer(self, message=None, alert=False, **_):
        self.answers.append((message, alert))


def callback(data, chat_id=100, private=True):
    return FakeCallback(pattern_match=match(ui.MENU_RE, data), data=data.encode(), chat_id=chat_id,
                        is_private=private, answers=[])


async def test_router_passes_args_page_and_tail(monkeypatch):
    seen = []

    async def handler(event, args, page, *, lang, chat_id, tail):
        seen.append((args, page, chat_id, tail))

    monkeypatch.setitem(ui.OPS, 'zz', handler)
    await ui.callback_menu.__wrapped__(callback('m:zz=1,a|7%1234567890'), lang='en', chat_id=-1001234567890)
    await ui.callback_menu.__wrapped__(callback('m:zz'), lang='en', chat_id=100)
    assert seen == [(['1', 'a'], 7, -1001234567890, '%1234567890'), ([], 1, 100, '')]


async def test_router_rejects_unknown_and_malformed(monkeypatch):
    async def handler(event, args, page, **_):
        int(args[0])

    monkeypatch.setitem(ui.OPS, 'zz', handler)
    for data in ('m:zq', 'm:zz', 'm:zz=x'):
        event = callback(data)
        await ui.callback_menu.__wrapped__(event, lang='en', chat_id=100)
        assert event.answers == [('Action invalid', True)], data


async def test_input_op_checks_the_router(monkeypatch):
    monkeypatch.setitem(ui.FIELDS, 'zz', ui.Field(None, 'menu_in_title', '', True, False, False))
    event = callback('m:in=zz,1')
    await ui.callback_menu.__wrapped__(event, lang='en', chat_id=100)  # an admin field via m:
    assert event.answers == [('Action invalid', True)]


def test_bot_link(monkeypatch):
    monkeypatch.setattr(env, 'bot_peer', SimpleNamespace(username='rss_bot'))
    assert ui.bot_link('g1234') == 'https://t.me/rss_bot?start=g1234'
    assert ui.bot_link() == 'https://t.me/rss_bot'
    assert ui.bot_link(kind='startchannel') == (
        'https://t.me/rss_bot?startchannel&admin=post_messages+edit_messages+delete_messages')
    assert ui.bot_link(kind='startgroup') == 'https://t.me/rss_bot?startgroup=1&admin=manage_topics+delete_messages'


def test_card_url():
    text, entities = html.parse('📰 <b>T</b>\n🔗 <a href="https://e.com/?a=1&amp;b=&quot;2&quot;">e.com</a> <a href="x">y</a>')
    assert ui.card_url(SimpleNamespace(entities=entities)) == 'https://e.com/?a=1&b="2"'
    assert ui.card_url(SimpleNamespace(entities=None)) is None and ui.card_url(None) is None


def real_callback(calls):
    peer = types.PeerUser(100)
    event = events.CallbackQuery.Event(
        types.UpdateBotCallbackQuery(query_id=1, user_id=100, peer=peer, msg_id=5, chat_instance=0), peer, 5)

    async def answer(*args, **_):
        calls.append(('answer', args))

    async def edit(text, **_):
        calls.append(('edit', text))
        raise MessageNotModifiedError(None)

    event.answer, event.edit = answer, edit
    return event


async def test_show_toasts_before_edit_and_ignores_not_modified():
    calls = []
    await ui.show(real_callback(calls), 'screen', toast='done')
    assert calls == [('answer', ('done',)), ('edit', 'screen')]


async def test_show_after_the_query_expired():
    from telethon.errors import QueryIdInvalidError

    calls = []
    event = real_callback(calls)

    async def answer(*_, **__):  # a slow op: the query is gone
        event._answered = True
        raise QueryIdInvalidError(None)

    event.answer = answer
    await ui.show(event, 'screen', toast='done')
    assert calls == [('edit', 'screen')]  # the screen is shown all the same
