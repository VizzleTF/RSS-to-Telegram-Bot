import contextvars
from datetime import datetime, timedelta, timezone

import aerich.version
import pytest
from aerich.models import Aerich
from tortoise import Tortoise

from src import db, env

upgrade_migrations_in_db = vars(db)['__upgrade_migrations_in_db']  # module-private, not name-mangled


@pytest.fixture(scope='module')
def database(run):
    try:
        run(db.init())  # fresh SQLite in the test config folder, applies all migrations
        yield
    finally:
        run(db.close())  # an open aiosqlite thread would keep pytest from exiting


def in_fresh_task(run, coro):
    """Run in a task that did not inherit db.init()'s contextvars, like monitor jobs and event handlers."""
    return run(env.loop.create_task(coro, context=contextvars.Context()))


def test_all_migrations_applied(run, database):
    migrations_dir = vars(db)['__MIGRATIONS_DIRS'][db.DB_TYPE] / 'models'
    files = sorted((p.name for p in migrations_dir.glob('[0-9]*_*.py')), key=lambda name: int(name.split('_')[0]))
    versions = run(Aerich.all().order_by('id').values_list('version', flat=True))
    assert list(versions) == files
    assert '5_20260202_message_thread_id.py' in versions


@pytest.mark.parametrize('version', ['0.7.2', '0.8.1', '0.10.1', '1.0.0'])
def test_supported_aerich_version(run, database, monkeypatch, version):
    monkeypatch.setattr(aerich.version, '__version__', version)
    run(upgrade_migrations_in_db())


@pytest.mark.parametrize('version', ['0.6.3', '0.5.0'])
def test_unsupported_aerich_version(run, database, monkeypatch, version):
    monkeypatch.setattr(aerich.version, '__version__', version)
    with pytest.raises(SystemExit):
        run(upgrade_migrations_in_db())


def test_datetimes_roundtrip_aware_utc(run, database):
    msk = timezone(timedelta(hours=3))
    next_check = datetime(2030, 1, 2, 3, 4, 5, 123456, tzinfo=msk)
    past = datetime(2020, 6, 7, 8, 9, 10, tzinfo=timezone.utc)

    async def write():
        await db.Feed.create(link='https://example.com/a.xml', title='a', next_check_time=next_check,
                             last_modified=next_check, entry_hashes=['a1'])
        await db.Feed.create(link='https://example.com/b.xml', title='b', next_check_time=past)
        # rows created by SQL defaults (old installs, manual fixes) hold naive UTC strings in SQLite
        await Tortoise.get_connection('default').execute_query(
            "INSERT INTO feed (link, title, state, error_count, next_check_time) "
            "VALUES ('https://example.com/c.xml', 'c', 1, 0, '2020-01-01 00:00:00')")

    async def read():
        now = datetime.now(timezone.utc)
        feeds = {f.title: f for f in await db.Feed.all()}
        due = await db.Feed.filter(next_check_time__lte=now).order_by('id').values_list('title', flat=True)
        return now, feeds, due

    in_fresh_task(run, write())
    now, feeds, due = in_fresh_task(run, read())

    a, b, c = feeds['a'], feeds['b'], feeds['c']
    for f in (a, b, c):
        for value in (f.created_at, f.updated_at, f.next_check_time):
            assert value.utcoffset() == timedelta(0)
    assert a.next_check_time == next_check and a.last_modified == next_check
    assert c.next_check_time == datetime(2020, 1, 1, tzinfo=timezone.utc)
    assert a.entry_hashes == ['a1']
    # the comparison Monitor._do_monitor_a_feed makes
    assert now < a.next_check_time and not now < b.next_check_time
    assert list(due) == ['b', 'c']
