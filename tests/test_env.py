"""src.env at import time: config folder permissions and .env precedence."""

import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def test_config_is_private_and_ignored_dot_env_keys_are_named(tmp_path):
    config = tmp_path / 'config'
    config.mkdir()
    (config / '.env').write_text('PORT=9999\nMULTIUSER=1\nHTTP_TIMEOUT=30\nEMPTY\n')
    environ = {k: v for k, v in os.environ.items() if not k.startswith('DATABASE')}
    environ.update(TOKEN='test', MANAGER='-1', PORT='8848', MULTIUSER='0', PYTHONPATH=str(ROOT))
    environ.pop('HTTP_TIMEOUT', None)
    script = (
        'import os\n'
        'from src import env\n'
        'open(os.path.join(env.config_folder_path, "new"), "w").close()\n'
        'print(env.PORT, env.MULTIUSER, env.HTTP_TIMEOUT)\n'
    )
    result = subprocess.run([sys.executable, '-c', script, '--config', str(config / 'sub')],
                            cwd=config, env=environ, capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stderr
    assert result.stdout.split('\n')[0] == '8848 False 30'  # the environment wins, .env fills the rest
    warning = next(line for line in result.stderr.splitlines() if 'Ignored in' in line)
    assert 'MULTIUSER, PORT' in warning and '9999' not in warning and 'HTTP_TIMEOUT' not in warning
    assert (config / 'sub').stat().st_mode & 0o077 == 0  # created by the bot: no access for others
    assert (config / 'sub' / 'new').stat().st_mode & 0o077 == 0
