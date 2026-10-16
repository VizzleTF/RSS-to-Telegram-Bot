"""Experimental rich messages (RICH_MESSAGES): the request, the rich HTML, the fallback and the auto-disable."""

import pytest
from telethon.errors import BadRequestError, FloodWaitError, UserIsBlockedError
from telethon.extensions import BinaryReader
from telethon.tl import functions, types

from src import env, locks, web
from src.parsing import message, rich, tgraph
from src.parsing.post import Post

USER = -1002
FEED_LINK = 'https://example.com/feed'
POST_LINK = 'https://example.com/post/1'
LONG = '<p>' + 'Lorem ipsum dolor sit amet. ' * 200 + '</p>'
TABLE = '<table><tr><th>a</th><th>b</th></tr><tr><td>1</td><td>2</td></tr></table>'


class FakeBot:
    """Records raw requests (rich messages) and send_message() calls (the legacy path)."""

    def __init__(self, request_errors=(), send_errors=()):
        self.requests = []
        self.sent = []
        self.request_errors = list(request_errors)
        self.send_errors = list(send_errors)

    async def get_input_entity(self, peer):
        return types.InputPeerChannel(1, 2)

    async def __call__(self, request):
        self.requests.append(request)
        if self.request_errors:
            raise self.request_errors.pop(0)
        return types.Updates([], [], [], 0, 0)

    def _get_response_message(self, request, result, entity):
        return types.Message(100, None, None, '')

    async def send_message(self, **kw):
        self.sent.append(kw)
        if self.send_errors:
            raise self.send_errors.pop(0)
        return types.Message(101, None, None, kw['message'])


@pytest.fixture
def bot(monkeypatch):
    """Offline engine (lazy media validation, no Telegraph token) and a fresh auto-disable state."""

    async def no_network(*_, **__):
        raise AssertionError('the rich message tests must not touch the network')

    monkeypatch.setattr(env, 'LAZY_MEDIA_VALIDATION', True)
    monkeypatch.setattr(web, 'get_medium_info', no_network)
    monkeypatch.setattr(tgraph, 'apis', None)
    monkeypatch.setattr(rich, '_failures', 0)
    monkeypatch.setattr(rich, '_disabled', False)
    fake = FakeBot()
    monkeypatch.setattr(env, 'bot', fake)
    return fake


@pytest.fixture
def rich_on(monkeypatch, bot):
    monkeypatch.setattr(env, 'RICH_MESSAGES', True)
    return bot


def send(run, html, **options):
    post = Post(html=html, title='Post title', feed_title='Feed title', link=POST_LINK, feed_link=FEED_LINK)
    run(post.send_formatted_post(user_id=USER, **options))


def rich_requests(bot):
    return [r for r in bot.requests if isinstance(r, functions.messages.SendMessageRequest) and r.rich_message]


@pytest.mark.parametrize('html', [LONG, TABLE, LONG + TABLE])
def test_flag_off_keeps_the_legacy_path(run, bot, monkeypatch, html):
    calls = []

    async def record(*args, **kwargs):
        calls.append(args)  # an exception here would be swallowed by the fallback of send_formatted_post()

    assert env.RICH_MESSAGES is False
    monkeypatch.setattr(Post, 'get_rich_html', record)
    send(run, html)
    assert calls == []  # the rich path is not even tried
    assert bot.requests == [] and bot.sent
    if html == LONG:  # AUTO mode, too long and no Telegraph token: a link message, as before
        assert [kw['message'] for kw in bot.sent] == ['Post title\n\nvia Feed title']


def test_request_serializes(run, bot):
    run(message.Message(USER, rich_html='<p>x</p><table><tr><td>1</td></tr></table>', silent=True).send(reply_to=42))
    run(message.MessageDispatcher(USER, html='<p>y</p>', message_thread_id=1, rich=True).send_messages())
    topic, general = bot.requests
    assert isinstance(topic.rich_message, types.InputRichMessageHTML)
    assert topic.rich_message.html == '<p>x</p><table><tr><td>1</td></tr></table>' and topic.message == ''
    assert topic.reply_to.reply_to_msg_id == 42 and topic.reply_to.top_msg_id is None
    assert topic.silent is True and topic.no_webpage is None
    assert general.reply_to is None and general.rich_message.html == '<p>y</p>'  # General (1) is never a reply_to
    for request in (topic, general):
        data = bytes(request)
        assert bytes(BinaryReader(data).tgread_object()) == data


def test_long_post_is_sent_as_one_rich_message(run, rich_on):
    html = (
        '<div onclick="x()"><p>Intro <a href="/rel">link</a> <a href="javascript:alert(1)">js</a></p>'
        '<script>alert(1)</script><p><img src="/a.jpg" width="600"></p></div>'
    ) + LONG
    send(run, html, message_thread_id=42, silent=True)
    [request] = rich_requests(rich_on)
    assert rich_on.sent == []
    out = request.rich_message.html
    assert out.startswith('<p><b><u>Post title</u></b></p><p>Intro <a href="https://example.com/rel">link</a> js</p>')
    assert '<img src="https://example.com/a.jpg"/>' in out and 'Lorem ipsum' in out
    assert 'script' not in out and 'onclick' not in out and 'javascript' not in out
    assert out.endswith(f'<p>via <a href="{POST_LINK}">Feed title</a></p>')
    assert request.reply_to.reply_to_msg_id == 42 and request.silent is True


def test_short_post_with_a_table_is_rich(run, rich_on):
    send(run, '<p>short</p>' + TABLE)
    [request] = rich_requests(rich_on)
    assert TABLE in request.rich_message.html
    assert rich_on.sent == []


@pytest.mark.parametrize('html, options', [
    ('<p>short</p>', {}),  # a normal message is enough
    ('<table><tr><td>a</td><td>b</td></tr></table>', {}),  # a single row is not a table for the parser either
    (LONG, {'send_mode': 1}),  # forced Telegraph
    (LONG, {'send_mode': 2}),  # forced message
    (LONG, {'send_mode': -1}),  # forced link
])
def test_other_posts_keep_the_legacy_path(run, rich_on, html, options):
    send(run, html, **options)
    assert rich_requests(rich_on) == [] and rich_on.sent


def test_rpc_error_falls_back_and_disables_after_repeated_failures(run, rich_on, caplog):
    rich_on.request_errors = [BadRequestError(None, 'RICH_MESSAGE_INVALID')] * rich.FAILURE_LIMIT
    for _ in range(rich.FAILURE_LIMIT):
        send(run, LONG)
    assert len(rich_requests(rich_on)) == rich.FAILURE_LIMIT
    assert len(rich_on.sent) == rich.FAILURE_LIMIT  # every post still went out the legacy way
    assert rich._disabled is True
    warnings = [r.getMessage() for r in caplog.records if r.levelname == 'WARNING']
    assert sum('as a rich message, falling back' in w for w in warnings) == rich.FAILURE_LIMIT
    assert sum('disabled until restart' in w for w in warnings) == 1

    send(run, LONG)
    assert len(rich_requests(rich_on)) == rich.FAILURE_LIMIT  # no more attempts until restart
    assert len(rich_on.sent) == rich.FAILURE_LIMIT + 1


def test_success_resets_the_failure_count(run, rich_on):
    rich_on.request_errors = [BadRequestError(None, 'RICH_MESSAGE_INVALID')] * (rich.FAILURE_LIMIT - 1)
    for _ in range(rich.FAILURE_LIMIT):
        send(run, LONG)
    assert rich._failures == 0 and rich._disabled is False
    assert len(rich_on.sent) == rich.FAILURE_LIMIT - 1


def test_chat_errors_are_not_counted(run, rich_on):
    rich_on.request_errors = [UserIsBlockedError(None)]
    rich_on.send_errors = [UserIsBlockedError(None)]
    with pytest.raises(UserIsBlockedError):  # the notifier sees the chat error of the legacy path, as before
        send(run, LONG)
    assert rich._failures == 0


def test_network_error_is_not_followed_by_a_legacy_copy(run, rich_on):
    # the rich message may have arrived with its reply lost: the outbox retries the post later instead
    rich_on.request_errors = [ConnectionError('Connection reset by peer')]
    with pytest.raises(ConnectionError):
        send(run, LONG)
    assert len(rich_requests(rich_on)) == 1 and rich_on.sent == []
    assert rich._failures == 0


def test_flood_is_not_counted(run, rich_on, monkeypatch):
    async def no_wait(*_, **__):
        pass

    monkeypatch.setattr(locks, 'user_flood_wait_background', no_wait)
    rich_on.request_errors = [FloodWaitError(None, 0)] * 2  # Message.send() gives up after two flood waits
    send(run, LONG)
    assert len(rich_requests(rich_on)) == 2 and len(rich_on.sent) == 1  # the post went out the legacy way
    assert rich._failures == 0


@pytest.mark.parametrize('link_preview', [0, 1])
def test_link_preview_of_the_legacy_path_is_kept(run, bot, monkeypatch, link_preview):
    """get_rich_html() fills the cache of the formatter, the legacy path must still get the user's link preview."""
    send(run, '<p>short</p>', link_preview=link_preview)
    expected = bot.sent[0]['link_preview']
    assert expected is bool(link_preview)
    monkeypatch.setattr(env, 'RICH_MESSAGES', True)
    send(run, '<p>short</p>', link_preview=link_preview)
    assert rich_requests(bot) == [] and bot.sent[1]['link_preview'] is expected


def build(html, header='', footer='', **kw):
    return rich.build_html(header, html, footer, FEED_LINK, **kw)


def test_build_html_sanitizes():
    assert build('<div><span style="x">a</span><style>p{}</style><iframe src="https://x"></iframe></div>') == 'a'
    assert build('<p><a href="https://e.com"><img src="https://e.com/1.jpg"></a> text</p>') == \
        '<p> text</p><img src="https://e.com/1.jpg"/>'  # media are separate blocks, the emptied link is gone
    assert build('<p>a<img src="https://e.com/1.jpg">b<video src="/v.mp4"><source></video></p>') == \
        '<p>ab</p><img src="https://e.com/1.jpg"/><video src="https://example.com/v.mp4"></video>'
    assert build('<video src="/v.mp4"><img src="/poster.jpg"></video>') == \
        '<video src="https://example.com/v.mp4"></video>'
    assert build('<figure><img src="https://e.com/1.jpg"><img src="https://e.com/2.jpg">'
                 '<figcaption>cap</figcaption></figure>') == \
        '<img src="https://e.com/1.jpg"/><img src="https://e.com/2.jpg"/>cap'
    assert build('<p>a<img src="https://e.com/1.jpg"></p>', keep_media=False) == '<p>a</p>'
    assert build('<p>a<img src="https://e.com/smile.gif" alt=":)" width="16"></p>') == '<p>a:)</p>'
    assert build('<p>a<img src="data:image/png;base64,AA"></p>') == '<p>a</p>'
    assert build('<table><thead><tr><th colspan="2" style="x">h</th></tr></thead>'
                 '<tbody><tr><td><p>1</p></td><td><ul><li>2</li></ul></td></tr></tbody></table>') == \
        '<table><tr><th colspan="2">h</th></tr><tr><td>1</td><td>2</td></tr></table>'
    assert build('<pre><p>code</p></pre><ol start="3" type="a"><li>x</li></ol>') == \
        '<pre>code</pre><ol start="3"><li>x</li></ol>'
    assert build('<p>body</p>', header='<b>T</b>\n#tag\n\n', footer='via x') == \
        '<p><b>T</b><br>#tag</p><p>body</p><p>via x</p>'
    assert build('<!DOCTYPE html><p>a<!-- hidden -->b<![CDATA[c]]><?pi x?></p>') == '<p>ab</p>'


def test_build_html_drops_the_blocks_emptied_by_media():
    img1, img2 = '<img src="https://e.com/1.jpg"/>', '<img src="https://e.com/2.jpg"/>'
    assert build(f'<ul><li>{img1}</li><li>{img2}</li></ul>') == img1 + img2
    assert build(f'<ol><li>{img1}</li><li>x</li></ol>') == f'<ol><li>x</li></ol>{img1}'
    assert build(f'<blockquote><p>{img1}</p></blockquote><h2>{img2}</h2>') == img1 + img2
    assert build(f'<table><tr><td>{img1}</td><td> </td></tr><tr><td></td><td></td></tr></table>') == img1
    assert build('<p>a</p><hr><p>b</p>') == '<p>a</p><hr/><p>b</p>'
    assert build(TABLE.replace('2', '')) == TABLE.replace('2', '')  # an empty cell of a table with text stays


def test_build_html_limits():
    assert build('<p>no table</p>', require_table=True) is None
    assert build(TABLE, require_table=True) == TABLE
    assert build('<table><tr>' + '<td>x</td>' * 21 + '</tr><tr><td>y</td></tr></table>') is None
    assert build('<img src="https://e.com/1.jpg">' * 51) is None
    assert build('<p>' + 'x' * 32769 + '</p>') is None
    assert build('<p>x</p>' * 499) is None
    assert build('<p>x</p>' * 498) is not None
    assert build('<p>' + '<b>' * 15 + 'x' + '</b>' * 15 + '</p>') is not None  # 16 levels
    assert build('<p>' + '<b>' * 16 + 'x' + '</b>' * 16 + '</p>') is None


def test_build_html_keeps_the_media_order():
    img1, img2 = '<img src="https://e.com/1.jpg"/>', '<img src="https://e.com/2.jpg"/>'
    assert build(f'<div><p>one</p>{img1}<p>two</p>{img2}<p>three</p></div>') == \
        f'<p>one</p>{img1}<p>two</p>{img2}<p>three</p>'  # a wrapper is not a block to lift media out of
    assert build(f'<section><p>one</p><figure>{img1}<figcaption>cap</figcaption></figure><p>two</p></section>') == \
        f'<p>one</p>{img1}cap<p>two</p>'
    assert build(f'<article><p>a{img1}b</p><p>c</p></article>') == f'<p>ab</p>{img1}<p>c</p>'
    assert build('<video><source type="video/mp4"><source src="/v.mp4"></video><p>t</p>') == \
        '<video src="https://example.com/v.mp4"></video><p>t</p>'  # as html_parser picks <source>
