"""Golden tests of the content engine: feed entry -> formatted post -> Telegram messages (text + entities).

The pipeline is the production one (parse_entry -> PostFormatter -> html_to_telegram_split), media are validated
lazily and page titles are faked, so nothing goes to the network.
"""

import pytest
from telethon.helpers import add_surrogate, del_surrogate

from src import env, web
from src.parsing import html_parser
from src.parsing.medium import MAX_MEDIA_PER_POST, UploadedImage
from src.parsing.post_formatter import PostFormatter
from src.parsing.splitter import html_to_telegram_split
from src.parsing.utils import parse_entry

FEED_LINK = 'https://example.com/feed'
POST_LINK = 'https://example.com/post/1'
LOREM = ('Lorem ipsum dolor sit amet, consectetur adipiscing elit, sed do eiusmod tempor incididunt ut labore et '
         'dolore magna aliqua. Ut enim ad minim veniam, quis nostrud exercitation ullamco laboris nisi ut aliquip '
         'ex ea commodo consequat. Duis aute irure dolor in reprehenderit in voluptate velit esse cillum dolore. ')


@pytest.fixture
def page_titles(monkeypatch):
    """Offline engine: lazy media validation, fake <iframe> titles (the fetched URLs are recorded)."""
    fetched = []

    async def get_page_title(url, *_, **__):
        fetched.append(url)
        return f'title of {url.rsplit("/", 1)[-1]}'

    async def no_network(*_, **__):
        raise AssertionError('the engine tests must not touch the network')

    monkeypatch.setattr(env, 'LAZY_MEDIA_VALIDATION', True)
    monkeypatch.setattr(web, 'get_page_title', get_page_title)
    monkeypatch.setattr(web, 'get_medium_info', no_network)
    return fetched


def ser(entities):
    out = []
    for entity in entities:
        d = entity.to_dict()
        name = d.pop('_').removeprefix('MessageEntity')
        out.append((name, d.pop('offset'), d.pop('length'), *(v for v in d.values() if v not in (None, ''))))
    return out


def render(run, html, *, feed_title='Feed title', title='Post title', link=POST_LINK, author=None, tags=None,
           enclosures=None, **options):
    """Return (post formatter, [(text, entities)]) the way MessageDispatcher would send the post."""
    entry = {'summary': html, 'title': title, 'link': link}
    if author:
        entry['author'] = author
    if tags:
        entry['tags'] = [{'term': tag} for tag in tags]
    if enclosures:
        entry['links'] = [{'rel': 'enclosure', 'href': url, 'type': type_} for url, type_ in enclosures]

    async def scenario():
        parsed = await parse_entry(entry, FEED_LINK)
        formatter = PostFormatter(html=parsed.content, title=parsed.title, feed_title=feed_title, link=parsed.link,
                                  author=parsed.author, tags=parsed.tags, feed_link=FEED_LINK,
                                  enclosures=parsed.enclosures)
        post, need_media, _ = await formatter.get_formatted_post(**options)
        media_count = 0
        if need_media:  # MessageDispatcher.generate_messages, without uploading
            media_and_types, invalid = await formatter.media.upload_all(None)
            media_count = len(media_and_types)
            if invalid:
                invalid_html = invalid.get_html()
                if len(invalid_html.split('\n')) == 2:
                    invalid_html = ' '.join(invalid_html.split('\n'))
                post += '\n\n' + invalid_html
        return formatter, media_count, html_to_telegram_split(post, 1024 if media_count else 4096,
                                                              media_count or -1, 4096)

    formatter, media_count, chunks = run(scenario())
    formatter.media_count = media_count
    return formatter, [(text, ser(entities)) for text, entities in chunks]


def entity_text(text, entity):
    """The text an entity covers (offsets are in UTF-16 code units)."""
    return del_surrogate(add_surrogate(text)[entity[1]:entity[1] + entity[2]])


TITLE = [('Bold', 0, 10), ('Underline', 0, 10)]


def via(offset):
    return ('TextUrl', offset, 10, POST_LINK)


def test_basic_formatting(run, page_titles):
    _, messages = render(
        run,
        '<p>Hello <b>bold</b> <i>italic</i> <u>under</u> <strong>strong</strong> <em>em</em> <code>code</code> '
        '<s>strike</s></p><h1>Head1</h1><h2>Head2</h2><h3>Head3</h3><p>Para &amp; more &lt;tag&gt;</p><hr>'
        '<pre><code class="language-python">x = 1 &lt; 2</code></pre><blockquote><p>Quoted text</p></blockquote>'
        '<p>after<br>line</p>',
        send_mode=2)
    assert messages == [(
        'Post title\n\nHello bold italic under strong em code strike\n\nHead1\n\nHead2\n\nHead3\n\nPara & more <tag>'
        '\n\n----------------------\nx = 1 < 2Quoted textafter\nline\n\nvia Feed title',
        TITLE + [('Bold', 18, 4), ('Italic', 23, 6), ('Underline', 30, 5), ('Bold', 36, 6), ('Italic', 43, 2),
                 ('Code', 46, 4), ('Bold', 59, 5), ('Underline', 59, 5), ('Bold', 66, 5), ('Underline', 73, 5),
                 ('Pre', 122, 9, 'python'), ('Blockquote', 131, 11), via(158)],
    )]


def test_links(run, page_titles):
    _, [(text, entities)] = render(
        run,
        '<p><a href="https://example.com/a?x=1&amp;y=2">plain link</a> <a href="/relative/path">relative</a> '
        '<a href="magnet:?xt=urn:btih:abcdef&amp;dn=Tom">Tom &amp; Jerry <b>S01</b></a> '
        '<a href="mailto:me@example.com">mail me</a> <a href="tg://resolve?domain=durov">tg</a> '
        '<a href="javascript:alert(1)">js</a> <a href="">empty</a> '
        '<a href="https://example.com/q?a=1&amp;region=us&amp;copy=2">entity-like query</a> '
        '<a href=\'https://example.com/"x\'>quote in href</a></p>',
        send_mode=2)
    # non-HTTP links become "text (<code>href</code>)" and their text is escaped once (it was escaped twice)
    assert text == ('Post title\n\nplain link relative Tom & Jerry S01 (magnet:?xt=urn:btih:abcdef&dn=Tom) '
                    'mail me (mailto:me@example.com) tg (tg://resolve?domain=durov) js  entity-like query '
                    'quote in href\n\nvia Feed title')
    assert entities == TITLE + [
        ('TextUrl', 12, 10, 'https://example.com/a?x=1&y=2'),
        ('TextUrl', 23, 8, 'https://example.com/relative/path'),
        ('Bold', 44, 3),
        ('Code', 49, 33),
        ('Code', 93, 21),
        ('Code', 120, 25),
        # the attribute is escaped: `&reg`/`&copy` are not decoded as entities, a quote does not end the href
        ('TextUrl', 151, 17, 'https://example.com/q?a=1&region=us&copy=2'),
        ('TextUrl', 169, 13, 'https://example.com/"x'),
        via(188),
    ]
    assert entity_text(text, entities[4]) == 'S01'


def test_nested_lists(run, page_titles):
    _, [(text, entities)] = render(
        run,
        '<ul><li>one</li><li>two<ul><li>two.a</li><li>two.b<ol><li>deep 1</li><li>deep 2</li></ol></li></ul></li>'
        '<li><p>three para</p></li></ul><ol><li>first</li><li>second</li></ol><li>orphan item</li>',
        send_mode=2)
    # each nested item keeps its own line (they used to be glued to the parent item)
    assert text == ('Post title\n\n● one\n● two\n    ● two.a\n    ● two.b\n        1. deep 1\n        2. deep 2\n'
                    '● three para\n\n1. first\n2. second\n\n● orphan item\n\nvia Feed title')
    assert [entity_text(text, e) for e in entities if e[0] == 'Bold'][1:] == [
        '● ', '● ', '● ', '● ', '1. ', '2. ', '● ', '1. ', '2. ', '● ']


def test_whitespace_in_quotes_and_items(run, page_titles):
    _, [(text, _)] = render(
        run,
        '<blockquote>   spaced quote   </blockquote><ul><li>  spaced item  </li><li>a<div>b</div>c</li>'
        '<li>x <b>y</b> z</li></ul><blockquote><b> bold </b> q </blockquote><ul><li><pre>  indented\n</pre></li></ul>',
        send_mode=2)
    # blockquote/li edges lose their <br>s only: the whitespace of text and <pre> stays
    assert text == ('Post title\n\nspaced quote\n● spaced item\n● a\nb\nc\n● x y z\n\n bold  q\n'
                    '●   indented\n\n\nvia Feed title')


def test_tables(run, page_titles, monkeypatch):
    html = ('<p>before</p><table><tr><td>Only</td><td>row</td></tr></table>'
            '<table><tr><td>col 1</td></tr><tr><td>col 2</td></tr></table>'
            '<table><tr><th>H1</th><th>H2</th></tr><tr><td>1</td><td>2</td></tr></table><p>after</p>')
    formatter, [(text, _)] = render(run, html, send_mode=2)
    # single-row/column tables are inlined, a real table is dropped unless TABLE_TO_IMAGE is set
    assert text == 'Post title\n\nbefore\nOnly\n\nrowcol 1\n\ncol 2\nafter\n\nvia Feed title'
    assert not formatter.media

    monkeypatch.setattr(env, 'TABLE_TO_IMAGE', True)
    monkeypatch.setattr(html_parser, 'convert_table_to_png', lambda table_html: b'png')
    parsed = run(html_parser.parse(html))
    assert [type(m) for m in parsed.media._media] == [UploadedImage]


def test_deep_nesting_is_flattened(run, page_titles):
    # 600 nested tags used to raise RecursionError, so the post was lost
    _, [(text, entities)] = render(
        run, '<p>top</p>' + '<b><i>' * 300 + 'deep text' + '</i></b>' * 300 + '<p>bottom</p>', send_mode=2)
    assert text == 'Post title\n\ntop\ndeep text\nbottom\n\nvia Feed title'
    assert sorted(entities[2:4]) == [('Bold', 16, 9), ('Italic', 16, 9)]  # 300 duplicates of each are merged


@pytest.mark.parametrize('nested', ['<ul><li>', '<div>', '<b><i>', '<blockquote><q>'])
def test_pathological_nesting_does_not_lose_the_post(run, page_titles, nested):
    _, [(text, _)] = render(run, '<p>top</p>' + nested * 3000 + 'deep text', send_mode=2)
    assert text.startswith('Post title\n\ntop') and 'deep text' in text


def test_many_entities_are_split_by_limit(run, page_titles):
    _, messages = render(run, '<p>' + ' '.join(f'<b>w{i}</b> <i>x{i}</i>' for i in range(80)) + '</p>',
                         send_mode=2)
    assert [len(entities) for _, entities in messages] == [90, 73]  # 163 entities, at most 100 per message
    for text, entities in messages:
        assert all(entity_text(text, e)[0] in 'wxPF' for e in entities)
    assert ' '.join(text for text, _ in messages).count('w') == 80


def test_contiguous_entities_are_merged(run, page_titles):
    _, [(text, entities)] = render(
        run,
        '<p>' + ''.join(f'<b>b{i}</b>' for i in range(120)) + ' tail</p>'
        '<p><a href="https://e.com/">one</a><a href="https://e.com/">two</a></p>'
        '<pre>block one</pre><pre>block two</pre>',
        send_mode=2)
    # 120 touching bolds used to count as 120 entities and split the post in two messages
    assert entities[2:6] == [('Bold', 12, 370), ('TextUrl', 389, 6, 'https://e.com/'), ('Pre', 396, 9),
                             ('Pre', 405, 9)]  # touching blocks are not merged
    assert entity_text(text, entities[2]).endswith('b119')


def test_surrogate_pairs(run, page_titles):
    _, [(text, entities)] = render(
        run,
        '<p>😀 Start <b>bold 🎉 text</b> and <a href="https://e.com/">link 👍</a> end 🇺🇦</p>'
        '<p>中文 <i>斜体</i> [doge] :smile:</p>',
        send_mode=2)
    assert text == 'Post title\n\n😀 Start bold 🎉 text and link 👍 end 🇺🇦\n\n中文 斜体 [doge] 😄\n\nvia Feed title'
    assert [entity_text(text, e) for e in entities[2:]] == ['bold 🎉 text', 'link 👍', '斜体', 'Feed title']


def test_long_text_split(run, page_titles):
    paragraphs = [f'{i}. <b>{LOREM[:40]}</b>{LOREM * 2}' for i in range(30)]
    _, messages = render(run, ''.join(f'<p>{p}</p>' for p in paragraphs), send_mode=2)
    assert [len(add_surrogate(text)) for text, _ in messages] == [3994, 3984, 3988, 3988, 4004]
    assert all(text.endswith('.') or text.endswith('Feed title') for text, _ in messages)  # split at line ends
    for text, entities in messages:
        assert {entity_text(text, e) for e in entities if e[0] == 'Bold'} <= {LOREM[:40], 'Post title'}


def test_long_emoji_split(run, page_titles):
    _, messages = render(run, '<p>' + ('😀😃 <b>bold 🎉</b> ' * 600) + '</p>', send_mode=2)
    assert [len(entities) for _, entities in messages] == [100, 100, 94, 100, 100, 100, 10]
    for text, entities in messages:
        assert len(add_surrogate(text)) <= 4096
        assert len(entities) <= 100
        # a bold split between two messages covers whole emoji (2 UTF-16 units) on both sides
        assert {entity_text(text, e) for e in entities if e[0] == 'Bold'} <= {'bold 🎉', 'Post title', 'bold', '🎉'}
    assert sum(text.count('bold 🎉') for text, _ in messages) == 599
    assert messages[1][0].endswith('bold') and messages[2][0].startswith('🎉')


def test_caption_limit(run, page_titles):
    formatter, messages = render(
        run, '<img src="https://example.com/c.jpg"><p>' + LOREM * 6 + '</p><p><b>end</b></p>', send_mode=2)
    assert formatter.media_count == 1
    assert [len(add_surrogate(text)) for text, _ in messages] == [941, 950]  # the first one is the caption (1024)
    assert [entity_text(messages[1][0], e) for e in messages[1][1]] == ['end', 'Feed title']


def test_media_dedup(run, page_titles):
    formatter, [(text, entities)] = render(
        run,
        '<p>media</p><img src="https://e.com/1.jpg"><img src="https://e.com/1.jpg">'
        '<img src="https://e.com/2.png" srcset="https://e.com/2.png 1x, https://e.com/2@2x.png 2x">'
        '<img srcset="https://e.com/2@2x.png 2x, https://e.com/2.png 1x">'
        '<video src="https://e.com/v.mp4" poster="https://e.com/p.jpg"></video><audio src="https://e.com/a.mp3">'
        '</audio><img src="https://e.com/anim.gif"><img src="/rel.jpg">',
        enclosures=[('https://e.com/1.jpg', 'image/jpeg'), ('https://e.com/doc.pdf', 'application/pdf'),
                    ('magnet:?xt=urn:btih:abc', 'application/x-bittorrent')],
        send_mode=2)
    assert [(type(m).__name__, m.original_urls) for m in formatter.media._media] == [
        ('Image', ('https://e.com/1.jpg',)),
        ('Image', ('https://e.com/2@2x.png', 'https://e.com/2.png')),
        ('Video', ('https://e.com/v.mp4',)),
        ('Audio', ('https://e.com/a.mp3',)),
        ('Animation', ('https://e.com/anim.gif',)),
        ('Image', ('https://example.com/rel.jpg',)),
        ('File', ('https://e.com/doc.pdf',)),
        ('File', ('magnet:?xt=urn:btih:abc',)),
    ]
    assert formatter.media_count == 4  # album of images and video, audio, gif, file
    assert text == 'Post title\n\nmedia\n\nvia Feed title\n\nInvalid media: file (magnet:?xt=urn:btih:abc)'


def test_media_limit_per_post(run, page_titles):
    formatter, [(text, entities)] = render(
        run, '<p>gallery</p>' + ''.join(f'<img src="https://e.com/{i}.jpg">' for i in range(MAX_MEDIA_PER_POST + 3)),
        send_mode=2)
    assert len(formatter.media) == MAX_MEDIA_PER_POST
    assert formatter.media_count == MAX_MEDIA_PER_POST // 10  # albums
    assert text.endswith('via Feed title\n\nMore media:\nimage\nimage\nimage')
    assert [e[3] for e in entities[-3:]] == [f'https://e.com/{i}.jpg' for i in range(MAX_MEDIA_PER_POST,
                                                                                         MAX_MEDIA_PER_POST + 3)]


def test_iframe_title_fetch_limit(run, page_titles):
    _, [(text, _)] = render(
        run, '<p>videos</p>' + ''.join(f'<iframe src="https://www.youtube.com/embed/v{i}"></iframe>' for i in range(7)),
        send_mode=2)
    assert len(page_titles) == html_parser.MAX_IFRAME_TITLE_FETCH == 5
    assert 'iframe (title of v4)\n\niframe (www.youtube.com)\n\niframe (www.youtube.com)' in text


def test_q_cite_and_code(run, page_titles):
    _, [(text, entities)] = render(
        run, '<p><q cite="https://e.com/src">quoted</q> <q cite="urn:isbn:123">isbn &amp; co</q> '
             '<code class="python">print()</code> <code>plain</code></p>',
        send_mode=2)
    assert text == 'Post title\n\n“quoted” “isbn & co (urn:isbn:123)” print() plain\n\nvia Feed title'
    assert entities == TITLE + [('TextUrl', 13, 6, 'https://e.com/src'), ('Code', 33, 12), ('Code', 48, 7),
                                ('Code', 56, 5), via(67)]


@pytest.mark.parametrize('style, expected', [
    (0, "Post title\n\ncontent by John\n\nvia John's blog"),
    (1, "John's blog\nPost title\n\ncontent by John"),
])
def test_author_hidden_when_in_displayed_feed_title(run, page_titles, style, expected):
    # display_via=1: the feed title is shown, and it already contains the author
    _, [(text, _)] = render(run, '<p>content by John</p>', author='John', feed_title="John's blog",
                            display_via=1, display_author=0, style=style)
    assert text == expected


def test_author_shown_when_not_in_feed_title(run, page_titles):
    _, [(text, _)] = render(run, '<p>content</p>', author='Jane', feed_title="John's blog", display_via=1)
    assert text.endswith("via John's blog (author: Jane)")


def test_tags_and_auto_mode(run, page_titles):
    _, [(text, entities)] = render(run, '<p>tagged</p>', tags=['python', 'C++', 'hello world', '中文'],
                                   display_entry_tags=1)
    assert text == 'Post title\n#python #C #hello_world #中文\n\ntagged\n\nvia Feed title'
    # AUTO mode, too long for one message and no Telegraph token: a link message
    _, [(text, entities)] = render(run, f'<p>{LOREM * 50}</p>')
    assert text == 'Post title\n\nvia Feed title'
    assert entities == TITLE + [via(16)]
