"""HTTP_MAX_BODY_SIZE: response bodies are read up to the limit, counted after decompression."""

import asyncio
import gzip
import threading
import time
import tracemalloc

import brotli
import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from src import env
from src.web import feed, feed_get, get, get_medium_info, req
from src.web.utils import BodyTooLargeError

LIMIT = 1024 * 1024
BOMB_SIZE = 64 * LIMIT  # decompressed size
GZIP_BOMB = gzip.compress(b'\0' * BOMB_SIZE)
BROTLI_BOMB = brotli.compress(b'\0' * BOMB_SIZE, quality=4)
# the gzip bomb passes the Content-Length check; the brotli one is small enough for the medium probe to read it all
assert len(GZIP_BOMB) < LIMIT and len(BROTLI_BOMB) < 1024
RSS = b'<?xml version="1.0"?><rss version="2.0"><channel><title>T</title><link>https://ex.com/</link></channel></rss>'


@pytest.fixture
def server(run, monkeypatch):
    monkeypatch.setattr(env, 'NETWORK_ALLOWLIST', ['127.0.0.0/8', '::1/128'])
    monkeypatch.setattr(env, 'HTTP_MAX_BODY_SIZE', LIMIT)

    async def small_gzip(_):
        return web.Response(body=gzip.compress(RSS), content_type='application/rss+xml',
                            headers={'Content-Encoding': 'gzip'})

    async def gzip_bomb(_):
        return web.Response(body=GZIP_BOMB, content_type='application/rss+xml', headers={'Content-Encoding': 'gzip'})

    async def medium(_):
        return web.Response(body=BROTLI_BOMB, content_type='application/octet-stream',
                            headers={'Content-Encoding': 'br'})

    async def chunked(request):  # no Content-Length: only the streaming count can stop it
        response = web.StreamResponse(headers={'Content-Type': 'application/rss+xml'})
        response.enable_chunked_encoding()
        await response.prepare(request)
        for _ in range(4):
            await response.write(b'x' * (LIMIT // 2))
        return response

    async def exact(_):
        return web.Response(body=b'x' * LIMIT, content_type='application/rss+xml')

    async def stall(request):  # announces a huge body and then stalls: must be refused without waiting for it
        response = web.StreamResponse(headers={'Content-Type': 'application/rss+xml',
                                               'Content-Length': str(10 * LIMIT)})
        await response.prepare(request)
        await response.write(b'<')
        for _ in range(100):
            if request.transport is None or request.transport.is_closing():
                break
            await asyncio.sleep(0.05)
        return response

    async def slow(request):  # a large body trickling in, so that several reads overlap
        response = web.StreamResponse(headers={'Content-Type': 'application/rss+xml'})
        response.enable_chunked_encoding()
        await response.prepare(request)
        for _ in range(8):
            await response.write(b'x' * (LIMIT // 10))
            await asyncio.sleep(0.05)
        return response

    app = web.Application()
    for handler in (small_gzip, gzip_bomb, medium, chunked, exact, stall, slow):
        app.router.add_get(f'/{handler.__name__}', handler)
    srv = TestServer(app, host='localhost')
    run(srv.start_server())
    yield srv
    run(srv.close())


def test_small_gzip_feed_passes(run, server):
    wf = run(feed_get(str(server.make_url('/small_gzip'))))
    assert wf.error is None and wf.rss_d.feed.title == 'T'


def test_limit_is_inclusive(run, server):
    assert len(run(get(str(server.make_url('/exact')))).content) == LIMIT


@pytest.mark.parametrize('path', ['/chunked', '/gzip_bomb'])
def test_too_large_refused(run, server, path):
    with pytest.raises(BodyTooLargeError):
        run(get(str(server.make_url(path))))
    wf = run(feed_get(str(server.make_url(path))))
    assert wf.error.error_name == 'body too large'
    assert wf.error.i18n_message('en') == 'ERROR: Response too large'


def _peak(run, coro):
    tracemalloc.start()
    try:
        result = run(coro)
        return result, tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()


def test_gzip_bomb_memory_stays_near_limit(run, server):
    url = str(server.make_url('/gzip_bomb'))
    run(feed_get(url))  # warm up: imports, caches, connection setup
    wf, peak = _peak(run, feed_get(url))
    assert wf.error.error_name == 'body too large'
    assert peak < 4 * LIMIT, peak  # unbounded reading peaks above BOMB_SIZE


def test_medium_bomb_memory_stays_near_limit(run, server):
    run(get_medium_info(str(server.make_url('/medium?warm-up'))))  # get_medium_info caches by URL
    info, peak = _peak(run, get_medium_info(str(server.make_url('/medium'))))
    assert info is None
    assert peak < 4 * LIMIT, peak


def test_content_length_refused_at_once(run, server):
    started = time.monotonic()
    with pytest.raises(BodyTooLargeError):
        run(get(str(server.make_url('/stall'))))
    assert time.monotonic() - started < 2  # the server holds the body for 5 s


def test_max_size_still_reads_a_prefix(run, server):
    # an explicit max_size (page titles, media probing) is not subject to the Content-Length refusal
    r = run(get(str(server.make_url('/chunked')), max_size=1024))
    assert r.status == 200 and 0 < len(r.content) <= 1024


def test_concurrent_medium_probes_stay_small(run, server, monkeypatch):
    # all media of a post are probed at once: a probe must not read up to HTTP_MAX_BODY_SIZE, 32 MiB by default
    monkeypatch.setattr(env, 'HTTP_MAX_BODY_SIZE', 32 * 1024 * 1024)
    run(get_medium_info(str(server.make_url('/medium?warm-up-concurrent'))))

    async def probes():
        return await asyncio.gather(*(get_medium_info(str(server.make_url(f'/medium?{i}'))) for i in range(16)))

    infos, peak = _peak(run, probes())
    assert infos == [None] * 16
    assert peak < 16 * 1024 * 1024, peak


def test_concurrent_reads_share_a_budget(run, server):
    # 0.8 * LIMIT each, 2 * LIMIT for all reads at once: some of 4 overlapping reads are refused, to be fetched later
    async def reads():
        return await asyncio.gather(*(get(str(server.make_url(f'/slow?{i}'))) for i in range(4)),
                                    return_exceptions=True)

    results = run(reads())
    refused = [r for r in results if isinstance(r, BodyTooLargeError)]
    read = [r for r in results if not isinstance(r, BaseException) and len(r.content) == 8 * (LIMIT // 10)]
    assert refused and read and len(refused) + len(read) == 4, results
    assert req._bytes_being_read == 0
    assert len(run(get(str(server.make_url('/slow?alone')))).content) == 8 * (LIMIT // 10)


def test_large_feeds_are_parsed_one_at_a_time(run, server, monkeypatch):
    monkeypatch.setattr(feed, 'LARGE_FEED_SIZE', 10)  # every feed is large
    parse = feed.bozo_exception_removal_wrapper
    lock = threading.Lock()
    active, most = 0, 0

    def slow_parse(*args, **kwargs):
        nonlocal active, most
        with lock:
            active += 1
            most = max(most, active)
        try:
            time.sleep(0.1)
            return parse(*args, **kwargs)
        finally:
            with lock:
                active -= 1

    monkeypatch.setattr(feed, 'bozo_exception_removal_wrapper', slow_parse)

    async def feeds():
        return await asyncio.gather(*(feed_get(str(server.make_url(f'/small_gzip?{i}'))) for i in range(3)))

    assert all(wf.error is None for wf in run(feeds()))
    assert most == 1
