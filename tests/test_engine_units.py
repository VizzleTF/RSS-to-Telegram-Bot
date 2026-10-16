"""Unit tests of the content engine helpers: entities, media dedup, HTML nodes, Telegraph, tables, minify guard."""

import logging
import random
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from telethon.extensions.html import parse
from telethon.tl.types import (MessageEntityBlockquote, MessageEntityBold, MessageEntityCode, MessageEntityItalic,
                               MessageEntityPre, MessageEntityTextUrl)

from src.parsing import tgraph
from src.parsing.html_node import Link
from src.parsing.medium import MAX_MEDIA_PER_POST, Animation, Image, Media, UploadedImage
from src.parsing.utils import merge_contiguous_entities, sort_entities

REPO = Path(__file__).resolve().parent.parent


def spans(entities):
    return [(type(e).__name__.removeprefix('MessageEntity'), e.offset, e.length) for e in entities]


def coverage(entities, size):
    """For each UTF-16 unit, the set of entity kinds covering it."""
    cov = [set() for _ in range(size)]
    for e in entities:
        kind = (type(e), getattr(e, 'url', None), getattr(e, 'language', None))
        for i in range(e.offset, e.offset + e.length):
            cov[i].add(kind)
    return cov


def test_merge_contiguous_entities():
    assert spans(merge_contiguous_entities([MessageEntityBold(0, 3), MessageEntityBold(3, 3),
                                            MessageEntityBold(6, 3)])) == [('Bold', 0, 9)]  # chained
    assert spans(merge_contiguous_entities([MessageEntityBold(0, 10), MessageEntityBold(2, 3)])) == [('Bold', 0, 10)]
    assert spans(merge_contiguous_entities([MessageEntityBold(0, 3), MessageEntityBold(4, 3)])) == [
        ('Bold', 0, 3), ('Bold', 4, 3)]  # a gap
    assert spans(merge_contiguous_entities([MessageEntityBold(0, 3), MessageEntityItalic(3, 3)])) == [
        ('Bold', 0, 3), ('Italic', 3, 3)]
    assert spans(merge_contiguous_entities([MessageEntityTextUrl(0, 3, 'https://a/'),
                                            MessageEntityTextUrl(3, 3, 'https://b/')])) == [
        ('TextUrl', 0, 3), ('TextUrl', 3, 3)]  # different URLs
    assert spans(merge_contiguous_entities([MessageEntityPre(0, 3, ''), MessageEntityPre(3, 3, ''),
                                            MessageEntityBlockquote(6, 2), MessageEntityBlockquote(8, 2)])) == [
        ('Pre', 0, 3), ('Pre', 3, 3), ('Blockquote', 6, 2), ('Blockquote', 8, 2)]  # touching blocks stay apart
    entities = [MessageEntityBold(0, 3), MessageEntityBold(3, 3)]
    merge_contiguous_entities(entities)
    assert spans(entities) == [('Bold', 0, 3), ('Bold', 3, 3)]  # the input is not modified


def test_sort_entities_drops_duplicates():
    entities = [MessageEntityBold(5, 1), MessageEntityItalic(0, 2), MessageEntityBold(5, 1), MessageEntityBold(5, 2)]
    assert spans(sort_entities(entities)) == [('Italic', 0, 2), ('Bold', 5, 1), ('Bold', 5, 2)]


def test_merge_keeps_formatting_on_random_entities():
    rnd = random.Random(42)
    kinds = (lambda o, n: MessageEntityBold(o, n), lambda o, n: MessageEntityItalic(o, n),
             lambda o, n: MessageEntityCode(o, n), lambda o, n: MessageEntityPre(o, n, 'py'),
             lambda o, n: MessageEntityTextUrl(o, n, 'https://a/'), lambda o, n: MessageEntityTextUrl(o, n, 'https://b/'))
    for _ in range(300):
        entities = []
        for _ in range(rnd.randrange(1, 40)):
            offset = rnd.randrange(0, 60)
            entities.append(rnd.choice(kinds)(offset, rnd.randrange(1, 10)))
        merged = merge_contiguous_entities(entities)
        assert coverage(merged, 70) == coverage(entities, 70)
        assert len(merged) <= len(entities)
        assert [e.offset for e in merged] == sorted(e.offset for e in merged)


def test_merge_on_real_html_keeps_formatting():
    html = ('<p><b>Release</b> <b>notes</b><b>!</b> see <a href="https://e.com/">the</a><a href="https://e.com/"> docs'
            '</a> and <i><b>nested</b></i><b> bold</b></p><pre>a</pre><pre>b</pre><blockquote>q1</blockquote>'
            '<blockquote>q2</blockquote><code>x</code><code>y</code>')
    text, entities = parse(html)
    merged = merge_contiguous_entities(entities)
    size = len(text.encode('utf-16-le')) // 2
    assert coverage(merged, size) == coverage(entities, size)
    assert spans(merged) == [('Bold', 0, 7), ('Bold', 8, 6), ('TextUrl', 19, 8), ('Italic', 32, 6), ('Bold', 32, 11),
                             ('Pre', 43, 1), ('Pre', 44, 1), ('Blockquote', 45, 2), ('Blockquote', 47, 2),
                             ('Code', 49, 2)]


def test_media_dedup_is_linear():
    media = Media()
    media.add(Image(['https://e.com/a.jpg', 'https://e.com/b.jpg']))
    media.add(Image(['https://e.com/b.jpg', 'https://e.com/a.jpg']))  # same URL set: duplicate
    media.add(Animation(['https://e.com/a.jpg', 'https://e.com/b.jpg']))  # another type: kept
    table = UploadedImage(b'png')
    media.add(table)
    media.add(table)
    media.add(UploadedImage(b'png'))
    assert [type(m).__name__ for m in media._media] == ['Image', 'Animation', 'UploadedImage', 'UploadedImage']

    media = Media()
    start = time.perf_counter()
    for i in range(20000):
        media.add(Image(f'https://e.com/{i % 10000}.jpg'))
    assert time.perf_counter() - start < 2  # was quadratic: seconds for a few thousand images
    assert len(media._media) == MAX_MEDIA_PER_POST
    assert len(media._overflow_media) == 10000 - MAX_MEDIA_PER_POST


def test_link_attribute_is_escaped():
    html = Link('x', 'https://e.com/?a=1&region=2&q="><a href="tg://evil">').get_html()
    assert html == ('<a href="https://e.com/?a=1&amp;region=2&amp;q=&quot;&gt;&lt;a href=&quot;tg://evil&quot;&gt;">'
                    'x</a>')
    text, [entity] = parse(html)
    assert text == 'x' and entity.url == 'https://e.com/?a=1&region=2&q="><a href="tg://evil">'
    # the same for media appended to Telegraph pages
    assert Image('https://e.com/a.jpg?a=1&b="2"').get_multimedia_html() == \
           '<img src="https://e.com/a.jpg?a=1&amp;b=&quot;2&quot;" />'


def test_new_telegraph_account_token_is_masked(run, caplog, monkeypatch):
    async def scenario():
        account = tgraph.Telegraph()

        async def create_account(**_):
            account.token = 'SECRET' * 10

        monkeypatch.setattr(account, 'create_account', create_account)
        try:
            await account.flood_wait(60)
        finally:
            await account.close()

    with caplog.at_level(logging.INFO, logger='RSStT.tgraph'):
        run(scenario())
    assert 'Created a new Telegraph account: ...CRET' in caplog.text
    assert 'SECRET' not in caplog.text


@pytest.mark.parametrize('nested', ['<a>', '<b><i>', '<div>', '<form>',
                                    # end tags that a careless depth estimate would count, while parsers do not
                                    '<div title="></div>">', "<div title='</div>'>", '<div><!--</div>-->', '<DIV></div>'])
def test_minify_survives_deep_nesting(nested):
    # minify-html(-onepass) used to overflow the native stack here: SIGSEGV killed the bot
    code = ('import sys; from src.compat import parsing_utils_html_validator_minify as m; '
            f'print(len(m({nested!r} * 20000 + "x")))')
    result = subprocess.run([sys.executable, '-c', code], cwd=REPO, capture_output=True, text=True, timeout=120)
    assert result.returncode == 0, result.stderr[-2000:]


@pytest.mark.parametrize('html, deep', [
    # long but shallow posts take the fast path (no BeautifulSoup)
    (''.join(f'<p>{i} <a href="https://x/{i}?a=1&amp;b=2">link</a> <b>b</b><br><img src="https://x/{i}.png" alt="it\'s">'
             '</p>' for i in range(400)), False),
    ('<ul>' + '<li>item <ul><li>sub</li></ul></li>' * 400 + '</ul>', False),
    ('<p><!-- wp:paragraph -->x</p>' * 400, False),
    ('<p><iframe src="https://y/e" allowfullscreen></iframe></p>' * 400, False),
    ('<p>x</p>' * 300 + '<div>' * 257, True),
    # what parsers may read differently is never trusted to close an element
    ('<div title="></div>">' * 300, True),
    ('<div><!--</div>-->' * 300, True),
    ('<!--> <div title="--> </div> ">' * 300, True),
    ('<div><!x </div>' * 300, True),
    ('<svg><![CDATA[</svg>]]>' * 300, True),
    ('<DIV></div>' * 300, True),
    ('<div\xa0x></div>' * 300, True),
    ('<div/>' * 300, True),
    ('<iframe><div a="</iframe></div>">' * 300, True),
    ('<div><script>"</div>"</script>' * 300, True),
    ('<div a"b></div>' * 300, True),
    ('<BR>' * 300, True),
    ('<a<b></a<b>' * 300, True),
])
def test_nesting_depth_estimate(html, deep):
    from src.compat.utils import _may_nest_too_deep
    assert _may_nest_too_deep(html) is deep


def test_minify_keeps_shallow_html():
    from src.compat import parsing_utils_html_validator_minify

    html = '<p>' + '<b>x</b> ' * 300 + '</p>'  # many tags, little depth: flattening does not apply
    assert parsing_utils_html_validator_minify(html).count('<b>') == 300


def test_table_drawing_is_thread_safe():
    from src.parsing import table_drawer

    tables = [f'<table><tr><th>H{i}</th><th>B</th></tr><tr><td>{i}</td><td>row {i} text</td></tr></table>'
              for i in range(3)]
    table_drawer._convert_table_to_png(tables[0])  # the first drawing of the shared figure differs
    expected = [table_drawer._convert_table_to_png(table) for table in tables]
    assert all(expected)
    with ThreadPoolExecutor(3) as executor:
        assert list(executor.map(table_drawer._convert_table_to_png, tables * 2)) == expected * 2
