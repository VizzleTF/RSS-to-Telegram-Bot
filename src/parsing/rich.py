#  RSS to Telegram Bot
#  Copyright (C) 2021-2024  Rongrong <i@rong.moe>
#
#  This program is free software: you can redistribute it and/or modify
#  it under the terms of the GNU Affero General Public License as
#  published by the Free Software Foundation, either version 3 of the
#  License, or (at your option) any later version.
#
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
#  GNU Affero General Public License for more details.
#
#  You should have received a copy of the GNU Affero General Public License
#  along with this program.  If not, see <https://www.gnu.org/licenses/>.

"""
Experimental rich messages (Bot API 10.1, TL layer 229), enabled by RICH_MESSAGES.

Long posts and posts with tables are sent as one rich message instead of a Telegraph link.
The rich HTML dialect: https://core.telegram.org/bots/api#rich-html-style
"""

from __future__ import annotations

from typing import Optional

from bs4 import BeautifulSoup
from bs4.element import PreformattedString
from typing_extensions import Final

from .. import env, log
from .utils import emojify, is_emoticon, isAbsoluteHttpLink, resolve_relative_link

logger = log.getLogger('RSStT.rich')

# https://core.telegram.org/bots/api#rich-message-limits
MAX_TEXT_LENGTH: Final = 32768
MAX_BLOCKS: Final = 500
MAX_MEDIA: Final = 50
MAX_TABLE_COLUMNS: Final = 20
MAX_DEPTH: Final = 16  # levels of nested formatting and blocks

FAILURE_LIMIT: Final = 3  # consecutive failures before the feature is disabled until restart

INLINE_TAGS: Final = frozenset({
    'a', 'b', 'strong', 'i', 'em', 'u', 'ins', 's', 'strike', 'del', 'code', 'mark', 'sub', 'sup', 'br',
})
BLOCK_TAGS: Final = frozenset({
    'p', 'h1', 'h2', 'h3', 'h4', 'h5', 'h6', 'pre', 'hr', 'ul', 'ol', 'li', 'blockquote', 'table', 'tr', 'th', 'td',
})
MEDIA_TAGS: Final = ('img', 'video', 'audio')
DROP_TAGS: Final = (
    'script', 'style', 'noscript', 'template', 'iframe', 'object', 'embed', 'svg', 'math', 'canvas', 'form', 'input',
    'button', 'select', 'textarea', 'head', 'title', 'meta', 'link',
)
COUNTED_BLOCKS: Final = (
    'p', 'h1', 'h2', 'h3', 'h4', 'h5', 'h6', 'pre', 'hr', 'ul', 'ol', 'li', 'blockquote', 'table', 'tr',
) + MEDIA_TAGS
LINK_SCHEMES: Final = ('http://', 'https://', 'mailto:', 'tel:')
CELL_ATTRS: Final = ('colspan', 'rowspan')

_failures = 0
_disabled = False


def enabled() -> bool:
    return env.RICH_MESSAGES and not _disabled


def report(ok: bool):
    """Count consecutive failures of rich messages, disable them until restart when there are too many."""
    global _failures, _disabled
    if ok:
        _failures = 0
        return
    _failures += 1
    if _failures >= FAILURE_LIMIT and not _disabled:
        _disabled = True
        logger.warning(f'Rich messages failed {_failures} times in a row, disabled until restart')


def _is_real_table(table) -> bool:
    """The parser only renders a table as a table (TABLE_TO_IMAGE) if it has several rows and columns."""
    rows = table.find_all('tr')
    return len(rows) > 1 and any(len(row.find_all(('td', 'th'))) > 1 for row in rows)


def build_html(
        header: str,
        html: str,
        footer: str,
        feed_link: Optional[str] = None,
        keep_media: bool = True,
        require_table: bool = False,
) -> Optional[str]:
    """
    Convert a post to the rich HTML dialect.

    :param header: Telegram HTML (newlines are line breaks) put before the content
    :param html: HTML content of the post
    :param footer: Telegram HTML put after the content
    :param feed_link: the base of relative links
    :param keep_media: keep images, videos and audios
    :param require_table: return None if the content has no table
    :return: rich HTML, None if the post is over the rich message limits or has no table while required
    """
    soup = BeautifulSoup(emojify(html), 'lxml')
    root = soup.body or soup

    for tag in root.find_all(DROP_TAGS):
        tag.decompose()
    for node in root.find_all(string=lambda s: isinstance(s, PreformattedString)):
        node.extract()  # comments, CDATA, processing instructions and doctypes are not in the dialect

    if require_table and not any(_is_real_table(table) for table in root.find_all('table')):
        return None

    for tag in root.find_all(MEDIA_TAGS):
        if tag.parent is None:
            continue  # fallback content of a medium, removed by tag.clear() below
        source = tag.find('source', src=True)
        src = resolve_relative_link(feed_link, tag.get('src') or (source and source['src']))
        if not keep_media or not isAbsoluteHttpLink(src) or is_emoticon(tag):
            alt = tag.get('alt') if tag.name == 'img' and keep_media else None
            tag.replace_with(alt) if alt else tag.decompose()
            continue
        tag.clear()
        tag.attrs = {'src': src}

    # unwrap the tags out of the dialect first, so that media below are lifted only out of real blocks
    for tag in root.find_all(True):
        if tag.name not in INLINE_TAGS and tag.name not in BLOCK_TAGS and tag.name not in MEDIA_TAGS:
            tag.unwrap()  # div, span, figure, thead, ...

    # media can only be separate blocks: move them out of paragraphs, links, list items and table cells
    anchors = {}
    for tag in root.find_all(MEDIA_TAGS):
        top = tag
        while top.parent is not root:
            top = top.parent
        if top is not tag:
            anchors.get(id(top), top).insert_after(tag.extract())
            anchors[id(top)] = tag

    for tag in root.find_all(True):
        name = tag.name
        if name in MEDIA_TAGS:
            continue
        if name not in INLINE_TAGS and tag.find_parent(('td', 'th', 'pre')):
            tag.unwrap()  # table cells and code blocks can contain only inline formatting
        elif name == 'a':
            href = resolve_relative_link(feed_link, tag.get('href'))
            if not href.startswith(LINK_SCHEMES) or not tag.get_text(strip=True):
                tag.unwrap()
            else:
                tag.attrs = {'href': href}
        elif name in {'td', 'th'}:
            tag.attrs = {k: v for k, v in tag.attrs.items() if k in CELL_ATTRS and v.isdigit()}
        elif name == 'ol' and tag.get('start', '').isdigit():
            tag.attrs = {'start': tag['start']}
        else:
            tag.attrs = {}

    for table in root.find_all('table'):
        rows = table.find_all('tr')
        if not rows:
            table.decompose()
        elif max(len(row.find_all(('td', 'th'))) for row in rows) > MAX_TABLE_COLUMNS:
            return None

    # blocks emptied by moving their media out; innermost first, so that an emptied list goes with its items
    for tag in reversed(root.find_all(BLOCK_TAGS - {'hr', 'tr', 'th', 'td'})):
        if not tag.get_text(strip=True):
            tag.decompose()

    root_depth = len(list(root.parents))
    if any(len(list(tag.parents)) - root_depth > MAX_DEPTH for tag in root.find_all(True)):
        return None

    body = root.decode_contents().strip()
    header, footer = (
        f'<p>{part.strip()}</p>'.replace('\n', '<br>') if part.strip() else ''
        for part in (header, footer)
    )
    if (
            len(root.get_text()) + len(header) + len(footer) > MAX_TEXT_LENGTH
            or len(root.find_all(MEDIA_TAGS)) > MAX_MEDIA
            or len(root.find_all(COUNTED_BLOCKS)) + 2 > MAX_BLOCKS
    ):
        return None
    return header + body + footer
