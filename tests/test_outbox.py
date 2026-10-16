"""At-least-once delivery: outbox rows written with the entry hashes, settled by the notifier, retried later."""

import asyncio
import base64
import contextvars
import os
import types as pytypes
from datetime import datetime, timedelta, timezone

import pytest

from tortoise.transactions import in_transaction

from src import db, env, health, metrics, web
from src.db.models import Outbox
from src.monitor import _notifier
from src.monitor._monitor import Monitor
from src.monitor._notifier import Notifier

ENTRIES = [
    {'guid': 'g1', 'link': 'https://example.com/1', 'title': 'one', 'summary': '<p>1</p>', 'published': 'x'},
    {'guid': 'g2', 'link': 'https://example.com/2', 'title': 'two', 'content': [{'type': 'text/html', 'value': '2'}]},
]


@pytest.fixture(scope='module')
def database(run):
    try:
        run(db.init())
        yield
    finally:
        run(db.close())


def in_fresh_task(run, aw):
    """Run in a task that did not inherit db.init()'s contextvars, like monitor jobs and event handlers."""
    async def wrapper():
        return await aw  # also takes querysets, which are awaitable but not coroutines

    return run(env.loop.create_task(wrapper(), context=contextvars.Context()))


class Bot:
    connected = True

    def is_connected(self):
        return self.connected


@pytest.fixture
def world(run, database, monkeypatch):
    """A feed with two active subs, a clean outbox and notify_all() captured instead of sending."""
    monkeypatch.setattr(env, 'bot', Bot())
    monkeypatch.setattr(Notifier, '_outbox_claims', {})
    notified = []

    async def notify_all(self):
        notified.append(self)

    monkeypatch.setattr(Notifier, 'notify_all', notify_all)

    async def setup():
        await Outbox.all().delete()
        await db.Sub.all().delete()
        await db.Feed.filter(link__startswith='https://outbox.test/').delete()
        user, _ = await db.User.get_or_create(id=1001)
        user2, _ = await db.User.get_or_create(id=1002)
        feed = await db.Feed.create(link='https://outbox.test/feed.xml', title='', entry_hashes=['old'])
        subs = [await db.Sub.create(user=u, feed=feed) for u in (user, user2)]
        return feed, subs

    feed, subs = in_fresh_task(run, setup())
    return pytypes.SimpleNamespace(feed=feed, subs=subs, notified=notified)


def fake_feed_get(link, entries):
    async def feed_get(*_, **__):
        return pytypes.SimpleNamespace(
            status=200, url=link, error=None,
            rss_d=pytypes.SimpleNamespace(entries=entries, feed=pytypes.SimpleNamespace(title='')),
            web_response=pytypes.SimpleNamespace(etag=None, last_modified=None, now=None),
            calc_next_check_as_per_server_side_cache=lambda: None,
        )

    return feed_get


def test_outbox_keeps_every_field_parse_entry_reads():
    import inspect
    import re

    from src.parsing.utils import parse_entry
    read = set(re.findall(r"entry\.get\('(\w+)'", inspect.getsource(parse_entry)))
    assert read and read <= set(_notifier.OUTBOX_ENTRY_KEYS)


def test_pack_entry_keeps_only_post_fields():
    packed = _notifier.pack_entry(ENTRIES[0])
    assert _notifier.unpack_entry(packed) == {k: v for k, v in ENTRIES[0].items() if k != 'published'}
    huge = {'summary': base64.b64encode(os.urandom(400_000)).decode()}  # incompressible
    assert _notifier.pack_entry(huge) is None


def test_monitor_writes_outbox_with_hashes(run, world, monkeypatch):
    monkeypatch.setattr(web, 'feed_get', fake_feed_get(world.feed.link, ENTRIES))
    in_fresh_task(run, Monitor()._do_monitor_a_feed(world.feed, datetime.now(timezone.utc)))

    feed = in_fresh_task(run, db.Feed.get(id=world.feed.id))
    rows = in_fresh_task(run, Outbox.all().order_by('id'))
    assert len(feed.entry_hashes) == 3  # two new ones and 'old'
    assert sorted((r.sub_id, _notifier.unpack_entry(r.entry)['guid']) for r in rows) == sorted(
        (s.id, g) for s in world.subs for g in ('g1', 'g2'))
    [notifier] = world.notified
    assert [e['guid'] for e in notifier._entries] == ['g2', 'g1']  # the earliest entry first
    assert set(notifier._outbox) == {(s.id, i) for s in world.subs for i in (0, 1)}
    assert set(Notifier._outbox_claims) == {r.id for r in rows}  # the retry task keeps off them


def test_disconnected_bot_skips_feed(run, world, monkeypatch):
    env.bot.connected = False
    monkeypatch.setattr(web, 'feed_get', None)  # must not be called
    in_fresh_task(run, Monitor()._do_monitor_a_feed(world.feed, datetime.now(timezone.utc)))
    assert in_fresh_task(run, db.Feed.get(id=world.feed.id)).entry_hashes == ['old']
    assert in_fresh_task(run, Outbox.all().count()) == 0


def test_periodic_task_marks_tick_and_skips_when_disconnected(run, world, monkeypatch):
    env.bot.connected = False
    monkeypatch.setattr(health, 'last_tick', None)

    async def no_retry():
        raise AssertionError('must not retry while disconnected')

    monkeypatch.setattr(Notifier, 'retry_outbox', no_retry)
    in_fresh_task(run, Monitor().run_periodic_task())
    assert health.tick_age() is not None


def _sent_values():
    return metrics._values[_notifier.POSTS_SENT].get((), 0), metrics._values[_notifier.POSTS_FAILED].get(
        metrics.labels(reason='retry'), 0)


def test_notifier_settles_rows(run, world, monkeypatch):
    outcomes = {world.subs[0].id: 'sent', world.subs[1].id: 'retry'}

    async def send(self, sub, post):
        return outcomes[sub.id]

    async def get_post(entry, *_):
        return object()

    monkeypatch.setattr(Notifier, '_send', send)
    monkeypatch.setattr(_notifier, 'get_post_from_entry', get_post)
    sent_before, retry_before = _sent_values()

    async def deliver():
        rows = await Notifier.enqueue(world.subs, ENTRIES)
        n = Notifier(feed=world.feed, subs=world.subs, entries=ENTRIES, outbox=rows)
        for sub in world.subs:
            await n._notify_sub(sub)

    in_fresh_task(run, deliver())
    rows = in_fresh_task(run, Outbox.all())
    assert {r.sub_id for r in rows} == {world.subs[1].id} and len(rows) == 2
    now = datetime.now(timezone.utc)
    for r in rows:
        assert r.attempts == 1
        assert now + timedelta(minutes=1) < r.next_try_at <= now + timedelta(minutes=2)
    assert Notifier._outbox_claims == {}  # released for the retry task
    assert _sent_values() == (sent_before + 2, retry_before + 2)


def test_retry_resends_due_rows_once(run, world):
    async def scenario():
        await Notifier.enqueue(world.subs[:1], ENTRIES)
        Notifier._outbox_claims.clear()  # a restart: nothing of the previous process is in flight
        await Notifier.retry_outbox()
        await Notifier.retry_outbox()  # the rows are being sent now, not again

    in_fresh_task(run, scenario())
    [notifier] = world.notified
    assert [e['guid'] for e in notifier._entries] == ['g1', 'g2']
    assert [s.id for s in notifier._subs] == [world.subs[0].id]
    assert notifier._feed.link == world.feed.link
    assert set(Notifier._outbox_claims) == {r.id for r in notifier._outbox.values()}


def test_retry_respects_backoff_and_lost_claims(run, world, monkeypatch):
    async def scenario():
        rows = await Notifier.enqueue(world.subs[:1], ENTRIES[:1])
        row = rows[world.subs[0].id, 0]
        await Notifier.retry_outbox()  # claimed by the (pretend) running notifier
        assert world.notified == []
        Notifier._outbox_claims[row.id] -= _notifier.OUTBOX_CLAIM_TTL + 1  # that notifier vanished
        await Notifier.retry_outbox()
        assert len(world.notified) == 1
        Notifier._outbox_claims.clear()
        await Outbox.filter(id=row.id).update(next_try_at=datetime.now(timezone.utc) + timedelta(minutes=5))
        await Notifier.retry_outbox()  # backing off
        assert len(world.notified) == 1

    in_fresh_task(run, scenario())


def test_retry_drops_expired_and_inactive(run, world):
    async def scenario():
        await Notifier.enqueue(world.subs, ENTRIES)
        Notifier._outbox_claims.clear()
        s0, s1 = world.subs
        await Outbox.filter(sub_id=s0.id, id__in=await Outbox.filter(sub_id=s0.id).limit(1).values_list(
            'id', flat=True)).update(attempts=_notifier.OUTBOX_MAX_ATTEMPTS)
        await Outbox.filter(sub_id=s0.id, attempts=1).update(
            created_at=datetime.now(timezone.utc) - _notifier.OUTBOX_TTL - timedelta(minutes=1))
        await db.Sub.filter(id=s1.id).update(state=0)
        expired_before = metrics._values[_notifier.POSTS_FAILED].get(metrics.labels(reason='expired'), 0)
        await Notifier.retry_outbox()
        assert metrics._values[_notifier.POSTS_FAILED][metrics.labels(reason='expired')] == expired_before + 2
        return await Outbox.all().count()

    assert in_fresh_task(run, scenario()) == 0
    assert world.notified == []


def test_deleted_sub_cascades(run, world):
    async def scenario():
        await Notifier.enqueue(world.subs, ENTRIES)
        await world.subs[0].delete()
        return await Outbox.all().values_list('sub_id', flat=True)

    assert set(in_fresh_task(run, scenario())) == {world.subs[1].id}


def test_outbox_pending_gauge(run, world):
    in_fresh_task(run, Notifier.enqueue(world.subs, ENTRIES))
    assert in_fresh_task(run, _notifier._outbox_pending()) == 4


def test_retry_skips_rows_claimed_during_its_queries(run, world, monkeypatch):
    """A monitor enqueuing while the retry task queries: the retry must not take rows committed after its snapshot."""
    orig = Outbox.create
    first_created = asyncio.Event()

    @classmethod
    async def create(cls, *a, **kw):
        if first_created.is_set() or Notifier._outbox_claims:
            first_created.set()  # a row is created and claimed already
            await asyncio.sleep(0.01)  # other tasks run between the inserts, like with a real DB round trip
        return await orig.__func__(cls, *a, **kw)

    monkeypatch.setattr(Outbox, 'create', create)

    async def monitor():
        async with in_transaction():
            rows = await Notifier.enqueue(world.subs, ENTRIES)
            await world.feed.save()
        return rows

    async def retry():
        await first_created.wait()
        await Notifier.retry_outbox()

    async def scenario():
        rows, _ = await asyncio.gather(monitor(), retry())
        return rows

    rows = in_fresh_task(run, scenario())
    assert len(rows) == 4
    assert not {r.id for n in world.notified for r in n._outbox.values()} & {r.id for r in rows.values()}


def test_rollback_when_feed_save_fails(run, world, monkeypatch):
    monkeypatch.setattr(web, 'feed_get', fake_feed_get(world.feed.link, ENTRIES))
    orig = db.Feed.save

    async def bad_save(self, *a, **kw):
        if 'entry_hashes' in (kw.get('update_fields') or ()):
            raise RuntimeError('db down')
        return await orig(self, *a, **kw)

    monkeypatch.setattr(db.Feed, 'save', bad_save)
    with pytest.raises(RuntimeError):
        in_fresh_task(run, Monitor()._do_monitor_a_feed(world.feed, datetime.now(timezone.utc)))
    assert in_fresh_task(run, Outbox.all().count()) == 0
    assert in_fresh_task(run, db.Feed.get(id=world.feed.id)).entry_hashes == ['old']
    assert world.notified == []
    assert Notifier._outbox_claims == {}  # no claims left on ids that a later row may reuse


def test_rollback_when_enqueue_fails_midway(run, world, monkeypatch):
    monkeypatch.setattr(web, 'feed_get', fake_feed_get(world.feed.link, ENTRIES))
    orig = Outbox.create
    calls = []

    @classmethod
    async def bad_create(cls, *a, **kw):
        calls.append(1)
        if len(calls) == 3:
            raise RuntimeError('boom')
        return await orig.__func__(cls, *a, **kw)

    monkeypatch.setattr(Outbox, 'create', bad_create)
    with pytest.raises(RuntimeError):
        in_fresh_task(run, Monitor()._do_monitor_a_feed(world.feed, datetime.now(timezone.utc)))
    assert in_fresh_task(run, Outbox.all().count()) == 0
    assert in_fresh_task(run, db.Feed.get(id=world.feed.id)).entry_hashes == ['old']
    assert Notifier._outbox_claims == {}


def test_cancelled_delivery_backs_off(run, world, monkeypatch):
    """A delivery cancelled midway (timeout, shutdown) is retried, but counted and backed off like a failure."""
    sent = []

    async def send(self, sub, post):
        sent.append(sub.id)
        if len(sent) == 2:
            await asyncio.sleep(3600)
        return 'sent'

    async def get_post(entry, *_):
        return object()

    monkeypatch.setattr(Notifier, '_send', send)
    monkeypatch.setattr(_notifier, 'get_post_from_entry', get_post)

    async def scenario():
        rows = await Notifier.enqueue(world.subs[:1], ENTRIES)
        n = Notifier(feed=world.feed, subs=world.subs[:1], entries=ENTRIES, outbox=rows)
        task = asyncio.ensure_future(n._notify_sub(world.subs[0]))
        await asyncio.sleep(0.3)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert Notifier._outbox_claims == {}
        assert await Outbox.all().values_list('attempts', flat=True) == [1]  # the first one was sent
        await Notifier.retry_outbox()
        assert len(world.notified) == 1
        [row] = await Outbox.all()
        assert row.attempts == 2 and row.next_try_at > datetime.now(timezone.utc) + timedelta(minutes=3)
        Notifier.release(world.notified[0]._outbox.values())  # that retry was cancelled too
        await Notifier.retry_outbox()
        assert len(world.notified) == 1  # backing off instead of resending every minute

    in_fresh_task(run, scenario())


def test_cancelled_partial_post_is_settled(run, world, monkeypatch):
    """Cancelled after the first part of the post was sent: settled like a partial failure, never resent whole."""
    async def send(self, sub, post):
        try:
            await asyncio.sleep(3600)
        except asyncio.CancelledError as e:
            e.sent_msgs = [object()]  # as MessageDispatcher marks it
            raise

    async def get_post(entry, *_):
        return object()

    monkeypatch.setattr(Notifier, '_send', send)
    monkeypatch.setattr(_notifier, 'get_post_from_entry', get_post)

    async def scenario():
        rows = await Notifier.enqueue(world.subs[:1], ENTRIES[:1])
        n = Notifier(feed=world.feed, subs=world.subs[:1], entries=ENTRIES[:1], outbox=rows)
        task = asyncio.ensure_future(n._notify_sub(world.subs[0]))
        await asyncio.sleep(0.1)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        return await Outbox.all().count()

    assert in_fresh_task(run, scenario()) == 0
    assert Notifier._outbox_claims == {}


def test_outbox_rows_per_sub_are_capped(run, world, monkeypatch):
    monkeypatch.setattr(_notifier, 'OUTBOX_MAX_ROWS_PER_SUB', 5)
    entries = [{'guid': f'g{i}', 'link': f'https://example.com/{i}', 'title': str(i)} for i in range(40)]
    packed = []
    pack_entry = _notifier.pack_entry
    monkeypatch.setattr(_notifier, 'pack_entry', lambda entry: packed.append(entry) or pack_entry(entry))

    async def scenario():
        await Notifier.enqueue(world.subs[:1], entries[:3])  # pending rows count towards the cap
        rows = await Notifier.enqueue(world.subs, entries)
        counts = {sub.id: await Outbox.filter(sub_id=sub.id).count() for sub in world.subs}
        return rows, counts

    rows, counts = in_fresh_task(run, scenario())
    s0, s1 = (sub.id for sub in world.subs)
    assert counts == {s0: 5, s1: 5}
    assert set(rows) == {(s0, 0), (s0, 1)} | {(s1, i) for i in range(5)}  # the earliest entries keep retries
    assert len(packed) == 3 + 5  # entries no sub has room for are not even packed


def test_failed_retry_releases_its_claims(run, world, monkeypatch):
    async def scenario():
        await Notifier.enqueue(world.subs[:1], ENTRIES)
        Notifier._outbox_claims.clear()
        orig = Outbox.filter

        def filter_(*a, **kw):
            qs = orig(*a, **kw)
            if 'id' in kw:  # the attempt counter update right after the claims
                raise ConnectionError('db gone for a moment')
            return qs

        monkeypatch.setattr(Outbox, 'filter', filter_)
        with pytest.raises(ConnectionError):
            await Notifier.retry_outbox()
        monkeypatch.setattr(Outbox, 'filter', orig)
        assert Notifier._outbox_claims == {}  # due on the next run instead of after OUTBOX_CLAIM_TTL
        await Notifier.retry_outbox()

    in_fresh_task(run, scenario())
    assert len(world.notified) == 1


def test_failed_url_migration_still_notifies(run, world, monkeypatch):
    monkeypatch.setattr(web, 'feed_get', fake_feed_get('https://outbox.test/moved.xml', ENTRIES))

    async def broken_migration(*_):
        raise RuntimeError('migration failed')

    from src.command import inner
    monkeypatch.setattr(inner.sub, 'migrate_to_new_url', broken_migration)
    in_fresh_task(run, Monitor()._do_monitor_a_feed(world.feed, datetime.now(timezone.utc)))
    [notifier] = world.notified
    assert len(notifier._outbox) == 4


def test_stopped_monitor_submits_nothing(monkeypatch):
    submitted = []
    m = Monitor()
    monkeypatch.setattr(m, '_stopped', False)
    monkeypatch.setattr(Monitor, '_do_monitor_task_bg_sync', lambda self, *a: submitted.append(a))
    m.submit_feeds([1], 'periodic task')
    m.stop()
    m.submit_feeds([2], 'periodic task')  # a chunk of the last tick, delayed with call_later()
    assert submitted == [([1], 'periodic task')]
