import pytest

from src import metrics


async def test_render_counters_and_gauges():
    metrics.counter('t_sent_total', 'Posts sent')
    metrics.inc('t_sent_total')
    metrics.inc('t_sent_total', 2, kind='media')

    async def depth():
        return 5

    metrics.gauge('t_depth', 'Queue depth', depth)
    metrics.gauge('t_by_state', 'Subs by state', lambda: {metrics.labels(state='a"b'): 3})
    text = await metrics.render()
    assert '# TYPE t_sent_total counter' in text
    assert 't_sent_total 1\n' in text
    assert 't_sent_total{kind="media"} 2\n' in text
    assert 't_depth 5\n' in text
    assert 't_by_state{state="a\\"b"} 3\n' in text


async def test_render_keeps_precision():
    metrics.gauge('t_big', 'Big values')
    metrics.set_value('t_big', 1234567)
    metrics.set_value('t_big', 1000003.7, kind='f')
    metrics.set_value('t_big', float('nan'), kind='nan')
    text = await metrics.render()
    assert 't_big 1234567\n' in text
    assert 't_big{kind="f"} 1000003.7\n' in text
    assert 't_big{kind="nan"} NaN\n' in text


def test_type_conflict():
    metrics.counter('t_conflict', 'x')
    with pytest.raises(ValueError):
        metrics.gauge('t_conflict', 'x')
