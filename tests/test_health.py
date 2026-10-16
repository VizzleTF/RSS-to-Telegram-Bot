import time
from types import SimpleNamespace

import pytest
from aiohttp.test_utils import TestClient, TestServer

from src import db, env, health, metrics, redirect_server
from src.monitor._stat import MonitorStat


@pytest.fixture
def get(run, monkeypatch):
    """GET a path from the bot's HTTP server: (status, headers, body)."""
    monkeypatch.setattr(health, 'last_tick', None)
    monkeypatch.setattr(health, 'ready', False)

    async def request(path):
        async with TestClient(TestServer(redirect_server.app)) as client:
            async with client.get(path, allow_redirects=False) as response:
                return response.status, response.headers, await response.text()

    return lambda path: run(request(path))


@pytest.fixture
def database(run):
    try:
        run(db.init())
        yield
    finally:
        run(db.close())


def test_healthz_startup_grace(get, monkeypatch):
    monkeypatch.setattr(redirect_server, '_started', time.monotonic())
    status, headers, body = get('/healthz')
    assert status == 200 and '"starting"' in body
    assert headers['Content-Type'].startswith('application/json')

    monkeypatch.setattr(redirect_server, '_started', time.monotonic() - redirect_server.STARTUP_GRACE - 1)
    status, _, body = get('/healthz')
    assert status == 503 and '"stuck"' in body


def test_healthz_tick(get, monkeypatch):
    monkeypatch.setattr(redirect_server, '_started', time.monotonic() - redirect_server.STARTUP_GRACE - 1)
    health.mark_tick()
    status, _, body = get('/healthz')
    assert status == 200 and '"ok"' in body

    monkeypatch.setattr(health, 'last_tick', time.monotonic() - redirect_server.TICK_MAX_AGE - 1)
    status, _, body = get('/healthz')
    assert status == 503 and '"stale"' in body


@pytest.mark.parametrize('ready, connected, db_ok, expected', [
    (True, True, True, 200),
    (False, True, True, 503),  # init not finished or shutting down
    (True, False, True, 503),  # Telegram disconnected
    (True, True, False, 503),  # DB down
])
def test_readyz(get, monkeypatch, ready, connected, db_ok, expected):
    async def fake_db_ok():
        return db_ok

    monkeypatch.setattr(redirect_server, '_db_ok', fake_db_ok)
    monkeypatch.setattr(env, 'bot', SimpleNamespace(is_connected=lambda: connected))
    health.set_ready(ready)
    status, _, body = get('/readyz')
    assert status == expected
    assert f'"db": {str(db_ok).lower()}' in body


def test_readyz_without_bot(get):
    assert get('/readyz')[0] == 503  # before the login env.bot is None


def test_db_check(run, database, monkeypatch):
    assert run(redirect_server._db_ok())

    def broken(_):
        raise ConnectionError('down')

    monkeypatch.setattr(redirect_server.Tortoise, 'get_connection', broken)
    assert not run(redirect_server._db_ok())


def test_metrics(get, run, database, monkeypatch):
    async def fill():
        user = await db.User.create(id=1234)
        feed = await db.Feed.create(link='https://example.com/m.xml', title='m')
        await db.Sub.create(user=user, feed=feed, state=1)
        await db.Sub.create(user=user, feed=await db.Feed.create(link='https://example.com/n.xml', title='n'),
                            state=0)

    run(fill())
    monkeypatch.setattr(redirect_server, '_counts_cache', (float('-inf'), {}))
    stat = MonitorStat()
    stat.start()
    stat.updated()
    stat.finish()

    status, headers, body = get('/metrics')
    assert status == 200
    assert headers['Content-Type'] == 'text/plain; version=0.0.4; charset=utf-8'
    assert '# TYPE rsstt_build_info gauge' in body
    assert f'rsstt_build_info{{version="{env.VERSION}"}} 1\n' in body
    assert '\nrsstt_uptime_seconds ' in body
    # other test modules share the DB
    for state in (0, 1):
        assert f'rsstt_subscriptions{{state="{state}"}} {run(db.Sub.filter(state=state).count())}\n' in body
    assert f'rsstt_feeds{{state="1"}} {run(db.Feed.filter(state=1).count())}\n' in body
    assert '# TYPE rsstt_monitor_events_total counter' in body
    assert 'rsstt_monitor_events_total{event="updated"} ' in body
    assert 'rsstt_monitor_in_progress ' in body

    # cumulative: a summary clears the periodic counters, not the Prometheus ones
    stat.print_summary()
    stat.print_summary()
    assert stat.totals()['updated'] == 1

    # the DB counts are cached for COUNTS_TTL
    inactive = run(db.Sub.filter(state=0).count())
    run(db.Sub.filter(state=0).update(state=1))
    assert f'rsstt_subscriptions{{state="0"}} {inactive}\n' in run(metrics.render())


def test_other_paths_redirect_to_the_fork(get):
    status, headers, _ = get('/whatever')
    assert status == 302
    assert headers['Location'] == 'https://github.com/VizzleTF/RSS-to-Telegram-Bot-2'
