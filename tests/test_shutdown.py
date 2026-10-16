import asyncio
import logging

import pytest
from telethon.errors import RPCError

from src import db, env
from src.helpers.bg import BgDecorator


def test_second_instance_cannot_lock_the_config_folder(tmp_path):
    pytest.importorskip('fcntl')
    first = env.lock_config_folder(str(tmp_path))
    try:
        with pytest.raises(SystemExit) as e:
            env.lock_config_folder(str(tmp_path))
        assert e.value.code == 1
    finally:
        first.close()
    env.lock_config_folder(str(tmp_path)).close()  # released together with the file


async def test_drain_waits_with_timeout_and_close_cancels_the_rest():
    bg = BgDecorator()
    done = []

    @bg
    async def job(delay, tag):
        await asyncio.sleep(delay)
        done.append(tag)

    await bg.init(loop=asyncio.get_running_loop())
    job.bg_sync(0.01, 'fast')
    job.bg_sync(30, 'slow')
    assert not await bg.drain(timeout=0.2)
    assert done == ['fast']
    await bg.close()
    assert await bg.drain(timeout=0)
    assert done == ['fast']


async def test_drain_waits_for_tasks_spawned_meanwhile():
    bg = BgDecorator()
    done = []

    @bg
    async def child():
        await asyncio.sleep(0.05)
        done.append('child')

    @bg
    async def parent():
        await asyncio.sleep(0.05)
        child.bg_sync()
        done.append('parent')

    await bg.init(loop=asyncio.get_running_loop())
    parent.bg_sync()
    assert await bg.drain(timeout=5)
    assert done == ['parent', 'child']


@pytest.fixture
def entrypoint():
    from src import entrypoint
    # importing entrypoint arms the watchdog on env.loop (log.init), disarm it for the test session
    for f in logging.getLogger('apscheduler.scheduler').filters:
        if watchdog := getattr(f, 'watchdog', None):
            watchdog._watchdog.cancel()
    return entrypoint


@pytest.fixture
def database(run):
    try:
        run(db.init())
        yield
    finally:
        run(db.close())


def test_bot_commands_are_set_only_when_changed(run, database, entrypoint, monkeypatch):
    sent = []
    fail = True

    async def fake_bot(request):
        sent.append(request)
        if fail:
            raise RPCError(request, 'FLOOD_WAIT_5', 420)

    async def no_sleep(*_, **__):
        pass

    monkeypatch.setattr(env, 'bot', fake_bot)
    monkeypatch.setattr(asyncio, 'sleep', no_sleep)
    stored = db.Option.filter(key=entrypoint.BOT_PROFILE_HASH_KEY)

    run(entrypoint.lazy())  # a failed request: retried on the next start
    assert len(sent) > 1
    assert not run(stored.exists())

    fail = False
    sent.clear()
    run(entrypoint.lazy())
    count = len(sent)
    assert count > 1 and run(stored.exists())

    sent.clear()
    run(entrypoint.lazy())  # plain restart
    assert sent == []

    run(stored.update(value='changed profile'))
    run(entrypoint.lazy())
    assert len(sent) == count


async def test_cancelled_batch_cancels_its_tasks():
    from src.helpers.timeout import BatchTimeout
    cancelled = []

    async def job(tag):
        try:
            await asyncio.sleep(3600)
        except asyncio.CancelledError:
            cancelled.append(tag)
            await asyncio.sleep(0.01)  # a cleanup that takes a moment, like settling an outbox row
            raise

    async def batch():
        async with BatchTimeout(func=job, timeout=3600, loop=asyncio.get_running_loop()) as call:
            call('a')
            call('b')

    task = asyncio.ensure_future(batch())
    await asyncio.sleep(0.05)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert sorted(cancelled) == ['a', 'b']
    assert not [t for t in asyncio.all_tasks() if 'BatchTimeout' in t.get_name()]


async def test_batch_cancelled_while_waiting_for_timed_out_tasks():
    from src.helpers.timeout import BatchTimeout
    timed_out = []

    async def job():
        try:
            await asyncio.sleep(3600)
        finally:
            await asyncio.sleep(3600)  # still cleaning up after the timeout cancelled it

    async def batch():
        async with BatchTimeout(func=job, timeout=0.05, loop=asyncio.get_running_loop(),
                                on_timeout=lambda e: timed_out.append(e)) as call:
            call()

    task = asyncio.ensure_future(batch())
    await asyncio.sleep(0.2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):  # not swallowed as the timeout of the job
        await task
    assert timed_out == []


def test_bg_close_cancels_notifier_subtasks(run, monkeypatch):
    """post(): after the drain, bg.close() must also stop the sends of the notifier before the connections close."""
    import types as pytypes

    from src.helpers.bg import bg
    from src.monitor._notifier import Notifier
    state = []

    async def send(self, sub, post):
        try:
            await asyncio.sleep(3600)  # a send in flight when SIGTERM comes
        except asyncio.CancelledError:
            state.append('cancelled')
            raise
        return 'sent'

    async def get_post(self, idx):
        return object()

    monkeypatch.setattr(Notifier, '_send', send)
    monkeypatch.setattr(Notifier, '_get_post', get_post)
    feed = pytypes.SimpleNamespace(id=1, link='https://x/feed', title='t')

    class Sub:  # hashable, Notifier keeps subs in a set
        id = feed_id = user_id = 1

    async def scenario():
        await bg.init(loop=env.loop)
        await Notifier(feed=feed, subs=[Sub()], entries=[{}]).notify_all()
        await asyncio.sleep(0.05)
        assert not await bg.drain(timeout=0.1)
        await bg.close()
        return [t for t in asyncio.all_tasks() if 'BatchTimeout' in t.get_name() and not t.done()]

    assert run(scenario()) == [] and state == ['cancelled']


def test_guest_subs_are_reported_when_multiuser_is_off(run, database, entrypoint, monkeypatch, caplog):
    import re

    def reported():
        caplog.clear()
        run(entrypoint.warn_unmanageable_subs())
        return int(m.group(1)) if (m := re.search(r'(\d+) active subs belong to guests', caplog.text)) else 0

    monkeypatch.setattr(env, 'MULTIUSER', False)
    before = reported()  # the test DB is shared

    async def setup():
        guest = await db.User.create(id=5151, state=0)
        user = await db.User.create(id=5152, state=1)
        feed = await db.Feed.create(link='https://example.com/guests.xml', title='g')
        await db.Sub.create(user=guest, feed=feed)
        await db.Sub.create(user=user, feed=feed)
        return guest, user, feed

    guest, user, feed = run(setup())
    try:
        assert reported() == before + 1
        monkeypatch.setattr(env, 'MULTIUSER', True)
        assert reported() == 0
    finally:
        run(guest.delete())
        run(user.delete())
        run(feed.delete())
