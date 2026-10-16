import json
import logging
from io import StringIO

import pytest

from src import env

log_handler = vars(env)['__log_handler']  # module-private, not name-mangled

TOKEN = '123456789:AAHdqTcvCH1vGWJxfSeofSAs0K5PALDsaw-'
TELEGRAPH = 'd3b25feccb89e508a9114afb82aa421fe2a9712b963b387cc5ad71e58722'


@pytest.mark.parametrize('text, expected', [
    ('postgres://bot:S3cret@pg:5432/rss', 'postgres://bot:***@pg:5432/rss'),
    ('T_PROXY socks5://user:p@ss:w0rd@10.0.0.1:1080 and http://u:x@h/', 'T_PROXY socks5://user:***@10.0.0.1:1080 and http://u:***@h/'),
    ('postgresql+asyncpg://:pw@host/db', 'postgresql+asyncpg://:***@host/db'),
    (f'https://api.telegram.org/bot{TOKEN}/getMe', 'https://api.telegram.org/bot123456789:***/getMe'),
    (f'Created a new Telegraph account: {TELEGRAPH}', 'Created a new Telegraph account: ***'),
    # nothing secret
    ('https://example.com:8080/a@b?x=1', 'https://example.com:8080/a@b?x=1'),
    ('socks5://172.17.0.1:1080', 'socks5://172.17.0.1:1080'),
    ('2026-10-16-12:30:45', '2026-10-16-12:30:45'),
    ('sha256 ' + 'ab' * 32, 'sha256 ' + 'ab' * 32),
])
def test_mask_secrets(text, expected):
    assert env.mask_secrets(text) == expected


def test_mask_registered_secrets(monkeypatch):
    monkeypatch.setitem(vars(env), '__secrets', ['proxy-password'])
    assert env.mask_secrets("{'password': 'proxy-password'}") == "{'password': '***'}"


def make_logger(json_format: bool) -> tuple[logging.Logger, StringIO]:
    stream = StringIO()
    logger = logging.getLogger(f'test.log.{json_format}')
    logger.handlers[:] = [log_handler(json_format, stream)]
    logger.propagate = False
    logger.setLevel(logging.INFO)
    return logger, stream


def test_text_format_masks_and_has_no_colors_off_tty():
    logger, stream = make_logger(json_format=False)
    try:
        raise ValueError(f'cannot connect to postgres://bot:S3cret@pg/rss with {TOKEN}')
    except ValueError as e:
        logger.error('DATABASE_URL=%s', 'postgres://bot:S3cret@pg/rss', exc_info=e)
    out = stream.getvalue()
    assert 'S3cret' not in out and 'AAHdq' not in out
    assert 'DATABASE_URL=postgres://bot:***@pg/rss' in out
    assert 'ValueError: cannot connect to postgres://bot:***@pg/rss with 123456789:***' in out
    assert '\x1b[' not in out  # StringIO is not a TTY


def test_json_format():
    logger, stream = make_logger(json_format=True)
    logger.warning('proxy %s', 'socks5://u:hunter22@proxy:1080')
    try:
        raise RuntimeError(TELEGRAPH)
    except RuntimeError:
        logger.exception('boom')
    first, second = map(json.loads, stream.getvalue().splitlines())
    assert first.keys() == {'ts', 'level', 'logger', 'msg'}
    assert first['level'] == 'WARNING' and first['logger'] == 'test.log.True'
    assert first['msg'] == 'proxy socks5://u:***@proxy:1080'
    assert first['ts'].endswith('+00:00')
    assert second['msg'] == 'boom'
    assert 'RuntimeError: ***' in second['exc'] and TELEGRAPH not in second['exc']
    assert '\x1b[' not in stream.getvalue()


def test_root_handler_masks():
    assert any(isinstance(f, env.SecretFilter) for h in logging.root.handlers for f in h.filters)
