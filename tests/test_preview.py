"""Home of the button menu (src/command/menu_home.py): links, the preview card, feed errors, home screens, S4."""

import re
import time
from datetime import datetime, timezone
from types import SimpleNamespace

import feedparser
import pytest
from telethon.extensions import html as tl_html
from telethon.tl import types

from src import db, env, web
from src.command import menu_home, ui
from src.command.inner import chats
from src.i18n import i18n

EN = i18n['en']
USER = 7140000001  # ids unique to this module: the test SQLite DB is shared
FRESH = 7140000002
LIMITED = 7140000003
MANAGER = 7140000009
CHANNEL_BARE, FORUM_BARE, GROUP_BARE = 7140000101, 7140000102, 7140000103
CHANNEL, FORUM, GROUP = (-1000000000000 - b for b in (CHANNEL_BARE, FORUM_BARE, GROUP_BARE))
NOW = datetime(2026, 10, 16, 12, 0, tzinfo=timezone.utc)

# the callback data the old handlers (entrypoint) accept, next to the menu ones
OLD_DATA = [r'^get_set_page\|\d+(%\+?\d+)?$', r'^set(=\d+(,\w+(,\w+)?)?)?(\|\d+)?(%\+?\d+)?$',
            r'^activate_all_subs(%\+?\d+)?$', r'^set_lang=[\w_\-]+(%\+?\d+)?$', r'^help$']


@pytest.mark.parametrize('text, url', [
    ('habr.com', 'https://habr.com'),
    ('  https://habr.com/ru/rss/all/  ', 'https://habr.com/ru/rss/all/'),
    ('кц.рф', 'https://кц.рф'),
    ('example.com:8080/feed.xml', 'https://example.com:8080/feed.xml'),
    ('HTTP://Example.COM/a?b=1#c', 'HTTP://Example.COM/a?b=1#c'),
    ('blog.my-site.co.uk/rss', 'https://blog.my-site.co.uk/rss'),
    ('file.txt', 'https://file.txt'),  # a known false positive: the preview says the site did not respond
])
def test_preview_re_takes_a_lone_link_or_domain(text, url):
    m = re.match(menu_home.PREVIEW_RE, text)
    assert m and menu_home.normalize_url(m['url']) == url


@pytest.mark.parametrize('text', [
    'https://a.com https://b.com',  # several links are subscribed at once by cmd_sub
    '1.2.3.4',
    'http://10.0.0.1/feed',
    '/sub https://habr.com',
    'hello',
    'localhost:8080',
    'see habr.com',
    'habr.c',
    'habr.123',
])
def test_preview_re_skips_the_rest(text):
    assert re.match(menu_home.PREVIEW_RE, text) is None


def entry(minutes_ago, key='published_parsed', **kwargs):
    return {key: time.gmtime(NOW.timestamp() - minutes_ago * 60), **kwargs}


def test_feed_stats():
    assert menu_home.feed_stats([], NOW) == (None, None)
    assert menu_home.feed_stats([{'title': 'undated'}], NOW) == (None, None)
    # one a day for two weeks: 7 in the last week
    assert menu_home.feed_stats([entry(60 + d * 24 * 60) for d in range(14)], NOW) == (1.0, 60)
    # a busy feed keeping its last 20 entries of the last 10 hours: not 20/7 a day
    per_day, ago = menu_home.feed_stats([entry(m * 30) for m in range(20)], NOW)
    assert per_day == 20 and ago == 0
    assert menu_home.feed_stats([entry(90, key='updated_parsed')], NOW) == (1.0, 90)
    assert menu_home.feed_stats([entry(-120)], NOW)[1] == 0  # dated in the future


def failed(error_name=None, status=-1, url='https://example.com/feed'):
    # like feed_get: the error carries the status caption, the feed the status code
    caption = str(status) if error_name == 'status code error' else None
    error = web.WebError(error_name=error_name, status=caption, url=url) if error_name else None
    return web.WebFeed(url=url, ori_url=url, status=status, error=error)


@pytest.mark.parametrize('wf, is_manager, expected', [
    (failed('network error'), False, (EN['menu_err_network'], EN['menu_hint_network'])),
    (failed('status code error', 404), False, (EN['menu_err_404'], EN['menu_hint_check_url'])),
    (failed('status code error', 403), False, (EN['menu_err_403'] % 403, EN['menu_hint_403'])),
    (failed('status code error', 401), False, (EN['menu_err_403'] % 401, EN['menu_hint_403'])),
    (failed('status code error', 502), False, (EN['menu_err_5xx'] % 502, EN['menu_hint_network'])),
    (failed('status code error', 418), False, (EN['menu_err_status'] % 418, EN['menu_hint_check_url'])),
    (failed('feed invalid', 200), False, (EN['menu_err_not_feed'], EN['menu_hint_not_feed'])),
    (failed(None, 200), False, (EN['menu_err_not_feed'], EN['menu_hint_not_feed'])),  # nothing sniffed
    (failed('URL invalid'), False, (EN['menu_err_bad_url'], EN['menu_hint_check_url'])),
    (failed('private network'), True, (EN['menu_err_private'], EN['menu_hint_private'])),
    (failed('private network'), False, (EN['menu_err_private'], '')),
    (failed('body too large', 200), False, (EN['menu_err_too_big'], EN['menu_hint_check_url'])),
    (failed('internal error'), False, (EN['internal_error'], '')),  # unknown: its own words, no 'ERROR:'
    (failed(url='https://t.me/durov'), False, (EN['menu_err_telegram'], EN['menu_hint_telegram_html'] % 'durov')),
    (failed(url='t.me/s/some_channel'), False,
     (EN['menu_err_telegram'], EN['menu_hint_telegram_html'] % 'some_channel')),
])
def test_explain_feed_error(wf, is_manager, expected):
    assert menu_home.explain_feed_error(wf, 'en', is_manager) == expected


@pytest.mark.parametrize('url, name', [
    ('https://telegram.dog/durov/123', 'durov'),
    ('telegram.me/durov?single', 'durov'),
    ('https://t.me/c/123/45', None),  # a private chat, not a channel name
    ('https://example.com/t.me/durov', None),
    ('https://t.me', None),
])
def test_telegram_channel_name(url, name):
    assert menu_home.telegram_channel_name(url) == name


def data_of(buttons):
    return [b.type.data.decode() for row in buttons for b in row if isinstance(b.type, types.InlineButtonTypeCallback)]


def assert_routable(buttons):
    """Every callback is at most 64 bytes and reaches a handler: the menu routers or an old one."""
    for data in data_of(buttons):
        assert len(data.encode()) <= 64, data
        assert any(re.match(p, data) for p in (ui.MENU_RE, ui.ADMIN_RE, *OLD_DATA)), data


def channel(bare, *, broadcast=False, forum=False, username=None, **rights):
    return types.Channel(id=bare, title=f'Chat {bare}', photo=types.ChatPhotoEmpty(), date=None, broadcast=broadcast,
                         megagroup=not broadcast, forum=forum, username=username,
                         admin_rights=types.ChatAdminRights(**rights) if rights else None)


@pytest.fixture(scope='module')
def database(run):
    try:
        run(db.init())
        run(db.User.update_or_create(defaults={'state': 1, 'lang': 'en'}, id=USER))
        yield
    finally:
        run(db.close())


@pytest.fixture
def world(monkeypatch, database):
    """The chat entities the menu looks up (no Telegram), the bot username and the manager."""
    monkeypatch.setattr(env, 'bot_peer', SimpleNamespace(username='rsstt_test_bot'))
    monkeypatch.setattr(env, 'MANAGER', {MANAGER})
    monkeypatch.setattr(chats, '_chats', {
        CHANNEL: channel(CHANNEL_BARE, broadcast=True, username='news'),
        FORUM: channel(FORUM_BARE, forum=True, manage_topics=True),
        GROUP: channel(GROUP_BARE),
    })


def test_cards_carry_their_url_first(run, world):
    url = 'https://example.com/feed?a=1&b="2"&c=<3>'
    rss_d = feedparser.parse(
        '<rss version="2.0"><channel><title>Tom &amp; Jerry</title><link>https://example.com</link>'
        '<item><title>Fish &amp;amp; chips</title><link>https://example.com/1</link></item>'
        '<item><title>Second</title><link>https://example.com/2</link></item></channel></rss>'
    )
    wf = web.WebFeed(url=url, ori_url=url, status=200, rss_d=rss_d)
    event = SimpleNamespace(sender_id=USER, chat_id=USER)
    text, buttons = run(menu_home._feed_card(event, wf, 'https://example.com/', lang='en', first_target=None))
    plain, entities = tl_html.parse(text)
    assert ui.card_url(SimpleNamespace(entities=entities)) == url
    assert 'Tom & Jerry' in plain and '• Fish & chips' in plain
    assert EN['menu_preview_sniffed'] % 'example.com' in plain
    assert data_of(buttons) == ['m:s', 'm:pc=1', 'm:pg=1', 'm:x']
    assert_routable(buttons)

    text, buttons = menu_home._error_card(url, 'why <not>', EN['menu_hint_check_url'], 'en', tail='%123')
    plain, entities = tl_html.parse(text)
    assert ui.card_url(SimpleNamespace(entities=entities)) == url and 'why <not>' in plain
    assert data_of(buttons) == ['m:rp%123', 'm:x']


def test_preview_offers_the_asked_chat_and_marks_subscribed_ones(run, world):
    url = 'https://example.com/already.xml'
    feed, _ = run(db.Feed.get_or_create(link=url, defaults={'title': 'Already'}))
    run(db.User.get_or_create(id=GROUP, defaults={'lang': 'null'}))
    run(db.Sub.get_or_create(user_id=GROUP, feed=feed, defaults={'state': 1}))
    run(chats.link_chat(USER, CHANNEL, 'News', chats.KIND_CHANNEL))
    run(chats.link_chat(USER, GROUP, 'Friends', chats.KIND_GROUP))
    rss_d = feedparser.parse('<rss version="2.0"><channel><title>Already</title></channel></rss>')
    wf = web.WebFeed(url=url, ori_url=url, status=200, rss_d=rss_d)
    event = SimpleNamespace(sender_id=USER, chat_id=USER)

    text, buttons = run(menu_home._feed_card(event, wf, None, lang='en', first_target=CHANNEL))
    rows = [[b.text for b in row] for row in buttons]
    assert rows[0] == [EN['menu_btn_to_chat'] % 'News'] and buttons[0][0].style.bg_success
    assert rows[1] == [EN['menu_btn_me_dm']]
    assert rows[2] == ['✔️ Friends']  # recent chats without the asked one; subscribed there already
    assert isinstance(buttons[2][0].type, types.InlineButtonTypeDisabled)
    assert data_of(buttons)[:2] == [f'm:s%{CHANNEL_BARE}', 'm:s']
    assert EN['menu_preview_already'] % 'Friends' in tl_html.parse(text)[0]
    assert_routable(buttons)


def test_own_home_from_welcome_to_menu(run, world):
    text, buttons = run(menu_home.home_screen(lang='en', chat_id=FRESH, viewer_id=FRESH, in_chat_id=FRESH))
    assert text == EN['menu_welcome_html']
    assert data_of(buttons) == ['m:a', 'm:pc', 'm:pg', 'm:lg', 'help']

    run(chats.link_chat(FRESH, GROUP, 'Friends', chats.KIND_GROUP))
    text, buttons = run(menu_home.home_screen(lang='en', chat_id=FRESH, viewer_id=FRESH, in_chat_id=FRESH))
    assert text == EN['menu_home_html'] % {'subs': 0, 'active': 0, 'chats': 1}
    assert data_of(buttons) == ['m:a', 'get_set_page|1', 'm:c', 'm:ma', 'm:lg', 'help']

    _, buttons = run(menu_home.home_screen(lang='en', chat_id=MANAGER, viewer_id=MANAGER, in_chat_id=MANAGER))
    assert 'ad:h' in data_of(buttons)


def test_chat_home_from_a_dm(run, world):
    text, buttons = run(menu_home.home_screen(lang='en', chat_id=FORUM, viewer_id=USER, in_chat_id=USER))
    tail = f'%{FORUM_BARE}'
    assert text.startswith(EN['menu_chat_group_html'].split('%')[0]) and EN['menu_chat_forum_mark'] in text
    assert data_of(buttons) == [f'm:a{tail}', f'get_set_page|1{tail}', f'm:ma{tail}', f'm:tp=0{tail}', f'm:lt{tail}',
                                f'm:lg{tail}', f'm:rf{tail}', f'm:dc{tail}', 'm:c']
    copy = next(b for row in buttons for b in row if isinstance(b.type, types.InlineButtonTypeCopy))
    assert copy.type.copy_text == str(FORUM)
    assert_routable(buttons)

    # a channel where the bot cannot post: say so and offer the link that grants the rights
    text, buttons = run(menu_home.home_screen(lang='en', chat_id=CHANNEL, viewer_id=USER, in_chat_id=USER))
    assert ' · @news' in text and EN['menu_chat_no_rights'] in text
    urls = [b.type.url for row in buttons for b in row if isinstance(b.type, types.InlineButtonTypeUrl)]
    assert urls == ['https://t.me/rsstt_test_bot?startchannel&admin=post_messages+edit_messages+delete_messages']


def test_group_card_in_a_topic(run, world):
    run(chats.remember_topic(FORUM, 45, 'Tech', chats.TOPIC_OPEN))
    run(db.User.update_or_create(defaults={'default_message_thread_id': None}, id=FORUM))
    text, buttons = run(menu_home.home_screen(lang='en', chat_id=FORUM, viewer_id=USER, in_chat_id=FORUM, thread=45))
    assert 'Tech' in text
    assert data_of(buttons) == ['m:a', 'm:dt', 'm:l=45|1', 'm:x']
    urls = [b.type.url for row in buttons for b in row if isinstance(b.type, types.InlineButtonTypeUrl)]
    assert urls == [f'https://t.me/rsstt_test_bot?start=t{FORUM_BARE}_45']

    run(db.User.filter(id=FORUM).update(default_message_thread_id=45))
    _, buttons = run(menu_home.home_screen(lang='en', chat_id=FORUM, viewer_id=USER, in_chat_id=FORUM, thread=45))
    assert buttons[1][0].text == EN['menu_btn_default_here_done']
    assert isinstance(buttons[1][0].type, types.InlineButtonTypeDisabled)

    _, buttons = run(menu_home.home_screen(lang='en', chat_id=GROUP, viewer_id=USER, in_chat_id=GROUP))
    assert data_of(buttons) == ['m:a', 'get_set_page|1', 'm:x']

    # a channel never shows the menu itself
    text, buttons = run(menu_home.home_screen(lang='en', chat_id=CHANNEL, viewer_id=None, in_chat_id=CHANNEL))
    assert text == EN['menu_channel_dm'] and buttons[0][0].type.url.endswith(f'?start=g{CHANNEL_BARE}')


def test_done_card(run, world):
    feed, _ = run(db.Feed.get_or_create(link='https://example.com/done.xml', defaults={'title': 'Done'}))
    run(db.User.update_or_create(defaults={'default_message_thread_id': None}, id=FORUM))
    sub, _ = run(db.Sub.get_or_create(user_id=FORUM, feed=feed, defaults={'state': 1}))
    tail = f'%{FORUM_BARE}'
    text, buttons = run(menu_home.done_card(sub, lang='en', dm_chat_id=USER))
    assert f'Chat {FORUM_BARE}' in text and EN['menu_topic_general'] in text
    assert data_of(buttons) == [f'm:tp={sub.id}|1{tail}', f'm:tn={sub.id}{tail}', f'm:sm={sub.id}{tail}',
                                f'set={sub.id}|1{tail}', f'm:a{tail}', f'm:h{tail}']
    assert_routable(buttons)

    sub, _ = run(db.Sub.get_or_create(user_id=USER, feed=feed, defaults={'state': 1}))
    text, buttons = run(menu_home.done_card(sub, lang='en', dm_chat_id=USER))
    assert EN['menu_done_sample'] in text and EN['menu_dest_dm'] in text
    assert data_of(buttons) == [f'set={sub.id}|1', 'm:a', 'm:h']


def test_subscribe_url_refuses_without_fetching(run, world):
    feed, _ = run(db.Feed.get_or_create(link='https://example.com/twice.xml', defaults={'title': 'Twice'}))
    run(db.Sub.get_or_create(user_id=USER, feed=feed, defaults={'state': 1}))
    assert run(menu_home.subscribe_url(USER, feed.link, lang='en')) == (None, EN['menu_toast_already'])

    run(db.User.update_or_create(defaults={'sub_limit': 0, 'lang': 'en'}, id=LIMITED))
    sub, err = run(menu_home.subscribe_url(LIMITED, 'https://example.com/new.xml', lang='en'))
    assert sub is None and err == EN['sub_limit_reached_prompt'] % (0, 0)


def test_add_input_without_a_link_keeps_the_prompt(run):
    event = SimpleNamespace(message=SimpleNamespace(document=None), is_private=True, chat_id=USER)
    err = run(menu_home.input_add(event, 'no link here', None, lang='en', chat_id=USER))
    assert err == EN['menu_hint_check_url']
