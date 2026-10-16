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


def test_outbox_migration(run, database):
    async def check():
        conn = Tortoise.get_connection('default')
        _, columns = await conn.execute_query("PRAGMA table_info(outbox)")
        user = await db.User.create(id=4242)
        feed = await db.Feed.create(link='https://example.com/outbox.xml', title='o')
        sub = await db.Sub.create(user=user, feed=feed)
        await db.models.Outbox.create(sub=sub, entry=b'\x00payload', next_try_at=datetime.now(timezone.utc))
        stored = await db.models.Outbox.get(sub_id=sub.id)
        await db.Sub.filter(id=sub.id).delete()  # a queryset delete: only the DB-level FK cascade applies
        left = await db.models.Outbox.filter(sub_id=sub.id).count()
        await user.delete()
        await feed.delete()
        return {c['name'] for c in columns}, stored, left

    columns, stored, left = in_fresh_task(run, check())
    assert columns == {'id', 'sub_id', 'entry', 'attempts', 'next_try_at', 'created_at', 'updated_at'}
    assert stored.entry == b'\x00payload' and stored.attempts == 0
    assert stored.next_try_at.utcoffset() == timedelta(0)
    assert left == 0


def test_outbox_migration_deactivates_subs_waiting_for_a_topic(run, database):
    # they got no posts before (the notifier skipped them), now the notifier ignores require_topic
    import importlib.util
    path = next((vars(db)['__MIGRATIONS_DIRS'][db.DB_TYPE] / 'models').glob('6_*_outbox.py'))
    spec = importlib.util.spec_from_file_location('outbox_migration', path)
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)

    async def check():
        conn = Tortoise.get_connection('default')
        user = await db.User.create(id=4343)
        cases = [(True, None), (True, 1), (True, 42), (False, None)]
        subs = [
            await db.Sub.create(user=user, feed=await db.Feed.create(link=f'https://example.com/topic{i}.xml', title='t'),
                                require_topic=require_topic, message_thread_id=thread_id)
            for i, (require_topic, thread_id) in enumerate(cases)
        ]
        await conn.execute_script(await migration.upgrade(conn))  # the table exists: only the data step acts
        states = [(await db.Sub.get(id=sub.id)).state for sub in subs]
        await user.delete()
        await db.Feed.filter(link__startswith='https://example.com/topic').delete()
        return states

    assert in_fresh_task(run, check()) == [0, 0, 1, 1]


def test_chat_registry_migration(run, database):
    from tortoise.exceptions import IntegrityError

    async def check():
        conn = Tortoise.get_connection('default')
        columns = {}
        for table in ('chat_link', 'chat_topic'):
            _, rows = await conn.execute_query(f'PRAGMA table_info({table})')
            columns[table] = {c['name'] for c in rows}
        _, indexes = await conn.execute_query('PRAGMA index_list(chat_link)')
        indexed = set()
        for index in indexes:
            _, cols = await conn.execute_query(f"PRAGMA index_info(\"{index['name']}\")")
            indexed.add(tuple(c['name'] for c in cols))
        link = await db.models.ChatLink.create(user_id=1, chat_id=-1004444, title='c')
        topic = await db.models.ChatTopic.create(chat_id=-1004444, topic_id=5, title='t')
        duplicates = []
        for model, kwargs in ((db.models.ChatLink, dict(user_id=1, chat_id=-1004444, title='c2')),
                              (db.models.ChatTopic, dict(chat_id=-1004444, topic_id=5, title='t2'))):
            try:
                await model.create(**kwargs)
            except IntegrityError:
                duplicates.append(model.__name__)
        defaults = link.kind, link.status, topic.state
        await link.delete()
        await topic.delete()
        return columns, indexed, duplicates, defaults

    columns, indexed, duplicates, defaults = in_fresh_task(run, check())
    common = {'id', 'created_at', 'updated_at', 'chat_id', 'title'}
    assert columns['chat_link'] == common | {'user_id', 'kind', 'status'}
    assert columns['chat_topic'] == common | {'topic_id', 'state'}
    assert {('chat_id',), ('user_id', 'chat_id')} <= indexed
    assert duplicates == ['ChatLink', 'ChatTopic']
    assert defaults == (0, 0, 0)
