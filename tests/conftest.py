"""Make `src` importable without a real bot: test token, throwaway config folder and SQLite DB."""

import atexit
import os
import shutil
import sys
import tempfile

import pytest

_config = tempfile.mkdtemp(prefix='rsstt-test-')
atexit.register(shutil.rmtree, _config, ignore_errors=True)
for _var in ('DATABASE_URL', 'DATABASE_PRIVATE_URL', 'DATABASE_PUBLIC_URL'):
    os.environ.pop(_var, None)
os.environ.update(TOKEN='test', MANAGER='-1')
# src.env reads sys.argv (config folder) and ./.env at import time: never pick up a developer's .env or DB
_argv, _cwd = sys.argv, os.getcwd()
sys.argv = [sys.argv[0], '--config', _config]
os.chdir(_config)
try:
    from src import env
finally:
    sys.argv = _argv
    os.chdir(_cwd)


@pytest.fixture(scope='session')
def run():
    """Run a coroutine on the bot loop (`env.loop`): code calling `env.loop.create_task()` needs it."""
    return env.loop.run_until_complete
