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

"""Tiny Prometheus text-format registry, enough for a handful of bot metrics without a dependency."""

from __future__ import annotations

import inspect
from collections.abc import Awaitable, Callable
from typing import Union

_Labels = tuple[tuple[str, str], ...]
_Value = Union[float, dict[_Labels, float]]

_meta: dict[str, tuple[str, str]] = {}  # name -> (type, help)
_values: dict[str, dict[_Labels, float]] = {}
_collectors: dict[str, Callable[[], Union[_Value, Awaitable[_Value]]]] = {}


def _register(name: str, type_: str, help_: str) -> None:
    if name in _meta and _meta[name][0] != type_:
        raise ValueError(f'Metric {name} already registered as {_meta[name][0]}')
    _meta[name] = (type_, help_)
    _values.setdefault(name, {})


def labels(**kv: object) -> _Labels:
    return tuple(sorted((k, str(v)) for k, v in kv.items()))


def counter(name: str, help_: str) -> None:
    _register(name, 'counter', help_)


def gauge(name: str, help_: str, collect: Callable[[], Union[_Value, Awaitable[_Value]]] = None) -> None:
    """`collect` (sync or async) is called on every scrape; it returns a value or {labels(...): value}."""
    _register(name, 'gauge', help_)
    if collect is not None:
        _collectors[name] = collect


def inc(name: str, value: float = 1, **kv: object) -> None:
    series = _values[name]
    key = labels(**kv)
    series[key] = series.get(key, 0) + value


def set_value(name: str, value: float, **kv: object) -> None:
    _values[name][labels(**kv)] = value


def _escape(v: str) -> str:
    return v.replace('\\', r'\\').replace('\n', r'\n').replace('"', r'\"')


def _format(value: float) -> str:
    value = float(value)
    if value != value:
        return 'NaN'
    if value in (float('inf'), float('-inf')):
        return '+Inf' if value > 0 else '-Inf'
    return str(int(value)) if value.is_integer() else repr(value)  # exact, unlike :g


async def render() -> str:
    for name, collect in _collectors.items():
        value = collect()
        if inspect.isawaitable(value):
            value = await value
        _values[name] = value if isinstance(value, dict) else {(): value}
    lines = []
    for name, (type_, help_) in _meta.items():
        lines.append(f'# HELP {name} {help_}')
        lines.append(f'# TYPE {name} {type_}')
        for key, value in _values[name].items():
            label_str = ','.join(f'{k}="{_escape(v)}"' for k, v in key)
            lines.append(f'{name}{{{label_str}}} {_format(value)}' if label_str else f'{name} {_format(value)}')
    return '\n'.join(lines) + '\n'
