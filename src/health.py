#  RSS to Telegram Bot
#  Copyright (C) 2026  RSStT contributors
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

"""Process-wide liveness/readiness signals, written by the runtime and read by the HTTP probes."""

from __future__ import annotations

import time
from typing import Optional

ready: bool = False  # init finished and the bot is serving
last_tick: Optional[float] = None  # time.monotonic() of the last monitor scheduler tick


def mark_tick() -> None:
    global last_tick
    last_tick = time.monotonic()


def set_ready(value: bool) -> None:
    global ready
    ready = value


def tick_age() -> Optional[float]:
    return None if last_tick is None else time.monotonic() - last_tick
