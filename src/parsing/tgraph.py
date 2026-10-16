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

from __future__ import annotations
from typing import Union, Optional
from typing_extensions import Final
from collections.abc import Awaitable

import asyncio
import json
import re
import time
from io import BytesIO
from html.parser import HTMLParser
from bs4 import BeautifulSoup
from contextlib import suppress
from aiohttp import ClientTimeout, ClientError, FormData
from aiohttp_retry import RetryClient
from aiohttp_socks import ProxyConnector

from .. import env, log
from .utils import is_emoticon, emojify, resolve_relative_link, isAbsoluteHttpLink
from ..web.media import construct_weserv_url
from ..aio_helper import run_async

convert_table_to_png: Optional[Awaitable]
if env.TABLE_TO_IMAGE:
    from .table_drawer import convert_table_to_png
else:
    convert_table_to_png = None

DOMAIN_PATTERN_TEMPLATE: Final[str] = r'^https?://(?:[^./]+\.)?(?:{domains})\.?(?:/|:|$)'
BLOCKED_BY_WESERV_DOMAIN: Final[set[str]] = {
    'sinaimg.cn',
    'wp.com',
}
BLOCKED_BY_WESERV_RE: Final[re.Pattern] = re.compile(
    DOMAIN_PATTERN_TEMPLATE.format(
        domains='|'.join(map(re.escape, BLOCKED_BY_WESERV_DOMAIN)),
    ),
    re.I,
)
ALLOW_REFERER_DOMAIN: Final[set[str]] = set(filter(None, {
    'wp.com',
    env.IMG_RELAY_SERVER.partition('://')[2].partition('/')[0].strip('.'),
    env.IMAGES_WESERV_NL.partition('://')[2].partition('/')[0].strip('.'),
}))
ALLOW_REFERER_RE: Final[re.Pattern] = re.compile(
    DOMAIN_PATTERN_TEMPLATE.format(
        domains='|'.join(map(re.escape, ALLOW_REFERER_DOMAIN)),
    ),
    re.I,
)

logger = log.getLogger('RSStT.tgraph')

apis: Optional[APIs] = None


async def init():
    global apis
    if env.TELEGRAPH_TOKEN:
        apis = APIs(env.TELEGRAPH_TOKEN)
        await apis.init()
        if not apis.valid:
            logger.error('Set up Telegraph failed, fallback to non-Telegraph mode.')
            apis = None


async def close():
    global apis
    if apis:
        await apis.close()
        apis = None


TELEGRAPH_API_URL: Final[str] = 'https://api.telegra.ph/'
TELEGRAPH_UPLOAD_URL: Final[str] = 'https://telegra.ph/upload'
TELEGRAPH_VOID_TAGS: Final = {'br', 'hr', 'img'}


class TelegraphError(Exception):
    """Telegraph API returned `ok: false`; the message is the raw error, e.g. `FLOOD_WAIT_5`."""


class _HtmlToNodes(HTMLParser):
    """Convert HTML to Telegraph nodes (https://telegra.ph/api#Node)."""

    def __init__(self):
        super().__init__()
        self.nodes: list = []
        self._parents: list[list] = []

    def handle_starttag(self, tag, attrs):
        if tag not in TELEGRAPH_ALLOWED_TAGS:
            raise ValueError(f'{tag} tag is not allowed')
        node = {'tag': tag}
        if attrs:
            node['attrs'] = dict(attrs)
        self.nodes.append(node)
        if tag not in TELEGRAPH_VOID_TAGS:
            self._parents.append(self.nodes)
            self.nodes = node['children'] = []

    def handle_endtag(self, tag):
        if tag in TELEGRAPH_VOID_TAGS:
            return
        if not self._parents:
            raise ValueError(f'"{tag}" tag closed but never opened')
        self.nodes = self._parents.pop()
        node = self.nodes[-1]
        if node['tag'] != tag:
            raise ValueError(f'"{tag}" tag closed instead of "{node["tag"]}"')
        if not node['children']:
            del node['children']

    def handle_data(self, data):
        if self.nodes and isinstance(self.nodes[-1], str):
            self.nodes[-1] += data
        else:
            self.nodes.append(data)


def html_to_nodes(html: str) -> list:
    parser = _HtmlToNodes()
    parser.feed(html)
    parser.close()
    if parser._parents:
        raise ValueError(f'"{parser._parents[-1][-1]["tag"]}" tag is not closed')
    return parser.nodes


class Telegraph:
    def __init__(self, token=None):
        self.token = token
        self.last_run = 0
        self._fc_lock = asyncio.Lock()  # lock: wait if exceed flood control
        self._request_lock = asyncio.Lock()  # lock: only one request can be sent at the same time
        proxy_connector = ProxyConnector(**env.TELEGRAPH_PROXY_DICT) if env.TELEGRAPH_PROXY_DICT else None
        self.session = RetryClient(connector=proxy_connector, timeout=ClientTimeout(total=10))

    async def close(self):
        await self.session.close()

    async def request(self, method: str, **params) -> dict:
        if self.token:
            params.setdefault('access_token', self.token)
        params = {k: v for k, v in params.items() if v is not None}
        async with self.session.post(TELEGRAPH_API_URL + method, data=params) as response:
            json_data = await response.json()
        if not json_data.get('ok'):
            raise TelegraphError(json_data.get('error') or 'UNKNOWN_ERROR')
        return json_data['result']

    async def create_account(self, short_name: str, author_name: str = None, author_url: str = None) -> dict:
        account = await self.request('createAccount', short_name=short_name, author_name=author_name,
                                     author_url=author_url)
        self.token = account['access_token']
        return account

    async def get_account_info(self) -> dict:
        return await self.request('getAccountInfo')

    async def upload(self, file) -> list[str]:
        form = FormData(quote_fields=False)
        form.add_field('file', file, filename='file')
        async with self.session.post(TELEGRAPH_UPLOAD_URL, data=form) as response:
            result = await response.json()
        if isinstance(result, dict) and 'error' in result:
            raise TelegraphError(result['error'])
        return [item['src'] for item in result if 'src' in item]

    async def create_page(self, title: str, content: str, author_name: str = None, author_url: str = None) -> dict:
        nodes = json.dumps(html_to_nodes(content))
        async with self._fc_lock:  # if not blocked, continue; otherwise, wait
            pass

        async with self._request_lock:
            await asyncio.sleep(max(0.5 - (time.time() - self.last_run), 0))  # avoid exceeding flood control
            page = await self.request('createPage', title=title, content=nodes, author_name=author_name,
                                      author_url=author_url)
            self.last_run = time.time()
            return page

    async def flood_wait(self, retry_after: int):
        if not self._fc_lock.locked():  # if not already blocking
            async with self._fc_lock:  # block any other sending tries
                retry_after += 1
                logger.info('Blocking any requests for this telegraph account due to flood control... '
                            f'({retry_after}s)')
                if retry_after >= 60:
                    # create a now account if retry_after sucks
                    await self.create_account(short_name='RSStT', author_name='Generated by RSStT',
                                              author_url='https://github.com/Rongronggg9/RSS-to-Telegram-Bot')
                    logger.warning(f'Wanna let me wait? No way! Created a new Telegraph account: ...{self.token[-4:]}')
                else:
                    await asyncio.sleep(retry_after)
                logger.info('Unblocked.')


class APIs:
    def __init__(self, tokens: Union[str, list[str]]):
        if isinstance(tokens, str):
            tokens = [tokens]
        self.tokens = tokens
        self._accounts: list[Telegraph] = []
        self._curr_id = 0

    async def init(self):
        for token in self.tokens:
            token = token.strip()
            account = Telegraph(token)
            try:
                if len(token) != 60:  # must be an invalid token
                    logger.warning('Telegraph API token may be invalid, create one instead.')
                    await account.create_account(short_name='RSStT', author_name='Generated by RSStT',
                                                 author_url='https://github.com/Rongronggg9/RSS-to-Telegram-Bot')
                await account.get_account_info()
                self._accounts.append(account)
            except TelegraphError as e:
                logger.warning(f'Telegraph API token may be invalid, create one instead: {e}')
                try:
                    await account.create_account(short_name='RSStT', author_name='Generated by RSStT',
                                                 author_url='https://github.com/Rongronggg9/RSS-to-Telegram-Bot')
                    self._accounts.append(account)
                except Exception as e:
                    logger.warning(f'Cannot set up one of Telegraph accounts: {e}', exc_info=e)
            except Exception as e:
                logger.warning(f'Cannot set up one of Telegraph accounts: {e}', exc_info=e)

    async def close(self):
        for account in self._accounts:
            await account.close()

    @property
    def valid(self):
        return bool(self._accounts)

    @property
    def count(self):
        return len(self._accounts)

    def get_account(self) -> Telegraph:
        if not self._accounts:
            raise TelegraphError('Telegraph token no set!')

        curr_id = self._curr_id if 0 <= self._curr_id < len(self._accounts) else 0
        self._curr_id = curr_id + 1 if 0 <= curr_id + 1 < len(self._accounts) else 0
        return self._accounts[curr_id]


TELEGRAPH_ALLOWED_TAGS: Final = {
    'a', 'aside', 'b', 'blockquote', 'br', 'code', 'em', 'figcaption', 'figure',
    'h3', 'h4', 'hr', 'i', 'iframe', 'img', 'li', 'ol', 'p', 'pre', 's',
    'strong', 'u', 'ul', 'video'
}

TELEGRAPH_REPLACE_TAGS: Final = {
    'strong': 'b',
    'em': 'i',
    'strike': 's',
    'del': 's',
    'ins': 'u',
    'big': 'b',
    'h1': 'h3',
    'h2': 'h4',
    'h3': 'b',
    'h4': 'u',
    'h5': 'p',
    'h6': 'p',
    'details': 'blockquote',
}

TELEGRAPH_TAGS_INSERT_BR_AFTER: Final = {
    'div', 'section', 'tr'
}

TELEGRAPH_DEL_TAGS: Final = {
    'table', 'svg', 'script', 'noscript', 'style', 'head', 'source'
}

TELEGRAPH_DISALLOWED_TAGS_IN_LI: Final = {
    'p', 'section'
}

TELEGRAPH_TAGS_ALLOW_ATTR: Final = {
    'a': 'href',
    'img': 'src',
    'iframe': 'src',
    'video': 'src',
}


class TelegraphIfy:
    def __init__(self, html: str = None, title: str = None, link: str = None, feed_title: str = None,
                 author: str = None, feed_link: str = None):
        self.retries = 0

        if not apis:
            raise TelegraphError('Telegraph token no set!')

        self.html = emojify(html)
        self.title = title
        self.link = link
        self.feed_title = feed_title
        self.author = author
        self.feed_link = feed_link

        self.telegraph_author = None
        self.telegraph_author_url = None
        self.telegraph_title = None
        self.telegraph_html_content = None

        self.task = env.loop.create_task(self.generate_page())

    async def generate_page(self):
        soup = await run_async(BeautifulSoup, self.html, 'lxml', prefer_pool='thread')

        for tag in soup.find_all(recursive=True):
            with suppress(ValueError, AttributeError):
                # add linebreak after certain tags
                if tag.name in TELEGRAPH_TAGS_INSERT_BR_AFTER:
                    tag.insert_after(soup.new_tag('br'))

                # remove tags that are not allowed in <li>
                if tag.name == 'li':
                    disallowed_tags = tag.find_all(TELEGRAPH_DISALLOWED_TAGS_IN_LI, recursive=True)
                    for disallowed_tag in disallowed_tags:
                        disallowed_tag.unwrap()

                # deal with inline quotes
                if tag.name == 'q':
                    tag.insert_before('“')
                    tag.insert_after('”')
                    cite = tag.get('cite')
                    if cite:
                        tag.name = 'a'
                        tag['href'] = cite
                        del tag['cite']
                    else:
                        tag.unwrap()

                # deal with tags itself
                if tag.name in TELEGRAPH_DEL_TAGS:
                    if tag.name == 'table':
                        rows = tag.find_all('tr')
                        if not rows:
                            tag.decompose()
                            continue
                        for row in rows:
                            columns = row.find_all(('td', 'th'))
                            if len(columns) != 1:
                                if env.TABLE_TO_IMAGE:
                                    table_img = await convert_table_to_png(str(tag))
                                    if table_img:
                                        with BytesIO(table_img) as buffer:
                                            url_l = await apis.get_account().upload(buffer)
                                        url = url_l[0] if url_l else None
                                        if url:
                                            tag.replace_with(soup.new_tag('img', src=url))
                                            continue
                                tag.decompose()
                                continue
                        tag.unwrap()
                    else:
                        tag.decompose()
                    continue
                elif tag.name in TELEGRAPH_REPLACE_TAGS:
                    old_name = tag.name
                    new_name = TELEGRAPH_REPLACE_TAGS[old_name]
                    tag.name = new_name
                    if old_name.startswith('h') and not new_name.startswith('h') and new_name != 'p':
                        # ensure take a whole line
                        tag.insert_before(soup.new_tag('br')) \
                            if (hasattr(tag.previous_sibling, 'name')
                                and tag.previous_sibling.name not in {'br', 'p'}
                                and not tag.previous_sibling.name.startswith('h')) \
                            else None
                        tag.insert_after(soup.new_tag('br'))
                elif tag.name not in TELEGRAPH_ALLOWED_TAGS:
                    tag.unwrap()  # remove disallowed tags
                    continue

                # verify tags
                if tag.name == 'a' and not tag.text:
                    tag.unwrap()  # remove invalid links
                    continue
                elif tag.name == 'img' and is_emoticon(tag):
                    alt = tag.get('alt')
                    tag.replace_with(alt) if alt else tag.decompose()  # drop emoticon
                    continue

                # deal with attributes
                if tag.name not in TELEGRAPH_TAGS_ALLOW_ATTR:
                    tag.attrs = {}  # remove all attributes
                    continue
                else:
                    attr_name = TELEGRAPH_TAGS_ALLOW_ATTR[tag.name]
                    attr_content = tag.attrs.get(attr_name)
                    if not attr_content:
                        tag.unwrap()
                        continue
                    attr_content = resolve_relative_link(self.feed_link, attr_content)
                    if not isAbsoluteHttpLink(attr_content):
                        tag.unwrap()
                        continue
                    if not ALLOW_REFERER_RE.match(attr_content):
                        if tag.name == 'video':
                            attr_content = env.IMG_RELAY_SERVER + attr_content
                        elif tag.name == 'img':
                            attr_content = (
                                env.IMG_RELAY_SERVER + attr_content
                                if BLOCKED_BY_WESERV_RE.match(attr_content)
                                else construct_weserv_url(attr_content)
                            )
                    tag.attrs = {attr_name: attr_content}

        if self.feed_title:
            self.telegraph_author = f"{self.feed_title}"
            if self.author and self.author not in self.feed_title:
                self.telegraph_author += f' ({self.author})'
            self.telegraph_author_url = self.link or ''
        else:
            self.telegraph_author = 'Generated by RSStT'
            self.telegraph_author_url = 'https://github.com/Rongronggg9/RSS-to-Telegram-Bot'

        self.telegraph_title = self.title or 'Generated by RSStT'
        self.telegraph_html_content = (soup.decode() +
                                       '<p>Generated by '
                                       '<a href="https://github.com/Rongronggg9/RSS-to-Telegram-Bot">RSStT</a>. '
                                       'The copyright belongs to the original author.</p>'
                                       # "If images cannot be loaded properly due to anti-hotlinking, "
                                       # "please consider install "
                                       # "<a href='https://greasyfork.org/scripts/432923'>this userscript</a>."
                                       + (f'<p><a href="{self.link}">Source</a></p>' if self.link else ''))

    async def telegraph_ify(self):
        await self.task  # wait for the page to be fully created

        if self.retries >= 3:
            raise OverflowError

        if self.retries >= 1:
            logger.debug('Retrying using another telegraph account...' if apis.count > 1 else 'Retrying...')

        telegraph_account = apis.get_account()
        try:
            telegraph_page = await telegraph_account.create_page(
                title=f'{self.telegraph_title[:60]}…' if len(self.telegraph_title) > 61 else self.telegraph_title,
                content=self.telegraph_html_content,
                author_name=self.telegraph_author[:128],
                author_url=self.telegraph_author_url[:512]
            )
            return telegraph_page['url']
        except TelegraphError as e:
            e_msg = str(e)
            if e_msg.startswith('FLOOD_WAIT_'):  # exceed flood control
                retry_after = int(e_msg.split('_')[-1])
                logger.debug(f'Flood control exceeded. Wait {retry_after}.0 seconds')
                self.retries += 1
                rets = await asyncio.gather(telegraph_account.flood_wait(retry_after), self.telegraph_ify())

                return rets[1]  # rets[0] is the result of flood_wait()
            raise e
        except (TimeoutError, asyncio.TimeoutError) as e:
            raise e  # aiohttp_retry will retry automatically, so it means too many retries if caught
        except (ClientError, ConnectionError) as e:
            if self.retries < 3:
                logger.debug(
                    f'Network error ({type(e).__name__}) occurred when creating telegraph page, will retry')
                return await self.telegraph_ify()
            raise e
