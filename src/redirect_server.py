#  RSS to Telegram Bot
#  Copyright (C) 2022-2024  Rongrong <i@rong.moe>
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
from typing import Optional

import asyncio
import time
from collections import Counter

from aiohttp import web
from tortoise import Tortoise
from tortoise.functions import Count

from . import db, env, health, log, metrics
from .i18n import REPO_URL
from .monitor._stat import Stat

logger = log.getLogger('RSStT.redirect_server')

TICK_INTERVAL = 60  # the monitor job runs every minute (entrypoint: CronTrigger(minute='*'))
TICK_MAX_AGE = 3 * TICK_INTERVAL  # /healthz fails after 3 missed ticks
STARTUP_GRACE = 5 * 60  # healthy without any tick for as long as the chart's startupProbe waits (10s x 30)
DB_TIMEOUT = 2
COUNTS_TTL = 30  # seconds to cache the DB counts for /metrics

_started = time.monotonic()
_counts_cache: tuple[float, dict[str, dict[int, int]]] = (float('-inf'), {})


async def redirect(_):
    raise web.HTTPFound(REPO_URL)


async def healthz(_):
    age = health.tick_age()
    if age is None:  # still starting up
        uptime = time.monotonic() - _started
        ok = uptime < STARTUP_GRACE
        body = {'status': 'starting' if ok else 'stuck', 'uptime': round(uptime)}
    else:
        ok = age < TICK_MAX_AGE
        body = {'status': 'ok' if ok else 'stale', 'tick_age': round(age)}
    return web.json_response(body, status=200 if ok else 503)


async def _db_ok() -> bool:
    try:
        await asyncio.wait_for(Tortoise.get_connection('default').execute_query('SELECT 1'), DB_TIMEOUT)
    except Exception as e:  # not initialized, closed, unreachable or timed out
        logger.debug('DB check failed', exc_info=e)
        return False
    return True


async def readyz(_):
    checks = {
        'init': health.ready,
        'telegram': bool(env.bot and env.bot.is_connected()),
        'db': await _db_ok(),
    }
    ok = all(checks.values())
    return web.json_response({'ready': ok, **checks}, status=200 if ok else 503)


async def _counts() -> dict[str, dict[int, int]]:
    global _counts_cache
    cached_at, counts = _counts_cache
    if time.monotonic() - cached_at < COUNTS_TTL:
        return counts
    try:
        counts = {
            name: dict(await model.annotate(n=Count('id')).group_by('state').values_list('state', 'n'))
            for name, model in (('subs', db.Sub), ('feeds', db.Feed))
        }
    except Exception as e:  # the DB is not ready yet: no series
        logger.debug('Failed to count subscriptions and feeds', exc_info=e)
        counts = {}
    _counts_cache = time.monotonic(), counts
    return counts


def _by_state(name: str):
    async def collect():
        return {metrics.labels(state=state): n for state, n in (await _counts()).get(name, {}).items()}

    return collect


def _collect_stats():
    """Copy MonitorStat/NotifierStat counts into the registry: rsstt_monitor_*, rsstt_notifier_*."""
    totals: dict[str, Counter] = {}
    in_progress: Counter = Counter()
    for stat in Stat.instances:
        kind = type(stat).__name__.removesuffix('Stat').lower()
        totals.setdefault(kind, Counter()).update(stat.totals())
        in_progress[kind] += stat.in_progress_count
    for kind, counter in totals.items():
        metrics.counter(f'rsstt_{kind}_events_total', f'{kind.capitalize()} task events by outcome')
        for event, n in counter.items():
            metrics.set_value(f'rsstt_{kind}_events_total', n, event=event.lower())
        metrics.gauge(f'rsstt_{kind}_in_progress', f'{kind.capitalize()} tasks in progress')
        metrics.set_value(f'rsstt_{kind}_in_progress', in_progress[kind])


metrics.gauge('rsstt_build_info', 'Bot version', lambda: {metrics.labels(version=env.VERSION): 1})
metrics.gauge('rsstt_uptime_seconds', 'Seconds since the process started', lambda: time.monotonic() - _started)
metrics.gauge('rsstt_subscriptions', 'Subscriptions by state (1 active, 0 inactive)', _by_state('subs'))
metrics.gauge('rsstt_feeds', 'Feeds by state (1 active, 0 inactive)', _by_state('feeds'))


async def metrics_handler(_):
    _collect_stats()
    return web.Response(
        body=(await metrics.render()).encode(),
        headers={'Content-Type': 'text/plain; version=0.0.4; charset=utf-8'},
    )


app = web.Application()
app.add_routes([
    web.get('/healthz', healthz),
    web.get('/readyz', readyz),
    web.get('/metrics', metrics_handler),
    web.route('*', '/{tail:.*}', redirect),  # last: the routes match in order
])


async def run(port: Optional[int] = 5000):
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, port=port)
    await site.start()
    logger.info(f'HTTP server (/healthz, /readyz, /metrics) listening on port {port}')


if __name__ == '__main__':
    web.run_app(app)
