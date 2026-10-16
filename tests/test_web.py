from io import BytesIO

import PIL.Image
import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from src import env
from src.web import feed_get, get, get_medium_info
from src.web.utils import YummyCookieJar

RSS = b'''<?xml version="1.0"?><rss version="2.0"><channel><title>T</title><link>https://ex.com/</link>
<item><title>Hello</title><link>https://ex.com/1</link><description>Body</description></item>
</channel></rss>'''


@pytest.fixture
def server(run, monkeypatch):
    """Local HTTP server: /feed (RSS + caching headers), /redirect (302 + Set-Cookie), /cookie, /img.png, /auth."""
    monkeypatch.setattr(env, 'NETWORK_ALLOWLIST', ['127.0.0.0/8', '::1/128'])  # loopback despite the SSRF guard
    png = BytesIO()
    PIL.Image.new('RGB', (12, 34)).save(png, 'PNG')

    async def feed(_):
        return web.Response(body=RSS, content_type='application/rss+xml',
                            headers={'Last-Modified': 'Sat, 03 Feb 2024 01:05:06 GMT', 'ETag': '"e"'})

    def redirect(to):
        async def handler(_):
            response = web.HTTPFound(to)
            response.set_cookie('session', 'yummy')
            raise response
        return handler

    async def cookie(request):
        return web.Response(text=request.cookies.get('session', 'none'))

    async def img(_):
        return web.Response(body=png.getvalue(), content_type='image/png')

    async def auth(request):
        if request.headers.get('Authorization') != 'Basic dTpw':  # u:p
            raise web.HTTPUnauthorized()
        return await feed(request)

    app = web.Application()
    app.router.add_get('/feed', feed)
    app.router.add_get('/redirect', redirect('/feed'))
    app.router.add_get('/redirect-cookie', redirect('/cookie'))
    app.router.add_get('/cookie', cookie)
    app.router.add_get('/img.png', img)
    app.router.add_get('/auth', auth)
    # a hostname, not an IP: aiohttp.CookieJar drops cookies set by IP hosts
    srv = TestServer(app, host='localhost')
    run(srv.start_server())
    yield srv
    run(srv.close())


def test_cookie_jar_instantiates(run):
    # aiohttp 3.13 added abstract members to AbstractCookieJar; a missing one breaks every request
    async def make():
        return YummyCookieJar()

    jar = run(make())
    assert len(jar) == 0 and not jar.unsafe and not jar.cookies and not jar.host_only_cookies


@pytest.mark.parametrize('path', ['/feed', '/redirect'])
def test_feed_get(run, server, path):
    url = str(server.make_url(path))
    wf = run(feed_get(url))
    assert wf.error is None and wf.status == 200
    assert wf.rss_d.feed.title == 'T' and len(wf.rss_d.entries) == 1
    assert wf.url == url  # only permanent redirects replace the feed URL
    assert wf.web_response.etag == '"e"'
    assert wf.web_response.last_modified.isoformat() == '2024-02-03T01:05:06+00:00'


def test_get_keeps_cookie_across_redirect(run, server):
    r = run(get(str(server.make_url('/redirect-cookie')), decode=True))
    assert r.status == 200 and r.content == 'yummy'


def test_get_medium_info(run, server):
    size, width, height, content_type = run(get_medium_info(str(server.make_url('/img.png'))))
    assert (width, height, content_type) == (12, 34, 'image/png') and size > 0


def test_feed_get_basic_auth(run, server):
    # credentials are sent and kept in the feed link: the monitor needs them on every later fetch
    url = str(server.make_url('/auth').with_user('u').with_password('p'))
    wf = run(feed_get(url))
    assert wf.error is None and wf.status == 200
    assert wf.url == url
