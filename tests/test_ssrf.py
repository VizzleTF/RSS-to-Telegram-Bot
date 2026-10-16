"""SSRF guard of src.web: non-global addresses are refused at connect time unless allowed."""

import asyncio
import logging
import socket

import aiohttp.abc
import aiohttp.connector
import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from src import env
from src.web import feed_get, get, req
from src.web.utils import PrivateNetworkError

RSS = b'<?xml version="1.0"?><rss version="2.0"><channel><title>T</title><link>https://ex.com/</link></channel></rss>'


@pytest.mark.parametrize('address, allowed', [
    ('8.8.8.8', True),
    ('2606:4700::1', True),
    ('::ffff:8.8.8.8', True),
    ('64:ff9b::808:808', True),  # NAT64 of a public IPv4
    ('127.0.0.1', False),
    ('0.0.0.0', False),
    ('0.1.2.3', False),
    ('10.1.2.3', False),
    ('172.16.0.1', False),
    ('192.168.1.1', False),
    ('100.64.0.1', False),  # CGNAT
    ('169.254.169.254', False),  # cloud metadata
    ('224.0.0.1', False),  # multicast, which ipaddress calls global
    ('255.255.255.255', False),
    ('::1', False),
    ('::', False),
    ('fe80::1', False),
    ('fe80::1%1', False),
    ('fd00::1', False),  # ULA
    ('ff0e::1', False),  # multicast
    ('::ffff:127.0.0.1', False),  # IPv4-mapped
    ('::ffff:10.0.0.1', False),
    ('64:ff9b::7f00:1', False),  # NAT64 of 127.0.0.1, which ipaddress calls global
    ('64:ff9b::a9fe:a9fe', False),  # NAT64 of 169.254.169.254
    ('::7f00:1', False),  # deprecated IPv4-compatible
    ('fec0::1', False),  # deprecated site-local, which ipaddress calls global
])
def test_is_address_allowed(monkeypatch, address, allowed):
    monkeypatch.setattr(env, 'NETWORK_ALLOWLIST', [])
    assert req.is_address_allowed(address) is allowed


def test_allowlist(monkeypatch):
    monkeypatch.setattr(env, 'NETWORK_ALLOWLIST', ['10.0.0.0/8', 'not-a-cidr', '', 'fd00::1/64'])
    assert req.is_address_allowed('10.1.2.3')
    assert req.is_address_allowed('::ffff:10.1.2.3')  # an IPv4 rule covers the mapped form
    assert req.is_address_allowed('fd00::5')
    assert not req.is_address_allowed('192.168.1.1')
    assert req._parse_allowlist(('10.0.0.1/8', 'nope', '::1')) == (
        req.ip_network('10.0.0.0/8'), req.ip_network('::1/128'))  # invalid entries are skipped


@pytest.fixture
def guard(monkeypatch):
    """The guard as deployed by default: private networks are not allowed, nothing allowlisted."""
    monkeypatch.setattr(env, 'ALLOW_PRIVATE_NETWORKS', False)
    monkeypatch.setattr(env, 'NETWORK_ALLOWLIST', [])
    return monkeypatch


@pytest.fixture
def servers(run):
    """Two feed servers on different loopback addresses: 127.0.0.1 redirects /redirect to 127.0.0.2."""
    async def feed(_):
        return web.Response(body=RSS, content_type='application/rss+xml')

    inner_app = web.Application()
    inner_app.router.add_get('/feed', feed)
    inner = TestServer(inner_app, host='127.0.0.2')
    run(inner.start_server())

    async def redirect(_):
        raise web.HTTPFound(str(inner.make_url('/feed')))

    outer_app = web.Application()
    outer_app.router.add_get('/feed', feed)
    outer_app.router.add_get('/redirect', redirect)
    outer = TestServer(outer_app, host='127.0.0.1')
    run(outer.start_server())
    yield outer, inner
    run(outer.close())
    run(inner.close())


@pytest.mark.parametrize('host', ['127.0.0.1', 'localhost', '[::ffff:127.0.0.1]'])
def test_loopback_refused(run, guard, servers, host):
    url = f'http://{host}:{servers[0].port}/feed'
    with pytest.raises(PrivateNetworkError):
        run(get(url))
    wf = run(feed_get(url))
    assert wf.error.error_name == 'private network' and wf.rss_d is None
    assert wf.error.i18n_message('en') == 'ERROR: Private network address not allowed'  # no network details


def test_allowlisted_and_allowed(run, guard, servers):
    url = str(servers[0].make_url('/feed'))
    guard.setattr(env, 'NETWORK_ALLOWLIST', ['127.0.0.1/32'])
    assert run(feed_get(url)).error is None
    guard.setattr(env, 'NETWORK_ALLOWLIST', [])
    guard.setattr(env, 'ALLOW_PRIVATE_NETWORKS', True)
    assert run(feed_get(url)).error is None


def test_redirect_to_private_refused(run, guard, servers):
    # the first hop is allowlisted, the redirect target is not: every hop goes through the same connector
    url = str(servers[0].make_url('/redirect'))
    guard.setattr(env, 'NETWORK_ALLOWLIST', ['127.0.0.1/32'])
    assert run(feed_get(url)).error.error_name == 'private network'
    guard.setattr(env, 'NETWORK_ALLOWLIST', ['127.0.0.1/32', '127.0.0.2/32'])  # control: the target is reachable
    assert run(feed_get(url)).error is None


class _FakeResolver(aiohttp.abc.AbstractResolver):
    """Resolves every name to 127.0.0.1, like a rebinding or internal DNS record."""

    def __init__(self, *_, **__):
        pass

    async def resolve(self, host, port=0, family=socket.AF_INET):
        return [{'hostname': host, 'host': '127.0.0.1', 'port': port, 'family': socket.AF_INET,
                 'proto': 0, 'flags': 0}]

    async def close(self):
        pass


class _DualStackResolver(_FakeResolver):
    """Resolves every name to ::1 or 127.0.0.1, as asked by the connector family."""

    async def resolve(self, host, port=0, family=socket.AF_INET):
        address = '::1' if family == socket.AF_INET6 else '127.0.0.1'
        return [{'hostname': host, 'host': address, 'port': port, 'family': family or socket.AF_INET,
                 'proto': 0, 'flags': 0}]


def test_name_resolving_to_private_refused(run, guard, servers):
    guard.setattr(aiohttp.connector, 'DefaultResolver', _FakeResolver)
    url = f'http://public.example:{servers[0].port}/feed'
    assert run(feed_get(url)).error.error_name == 'private network'
    guard.setattr(env, 'ALLOW_PRIVATE_NETWORKS', True)  # control: the name really leads to the server
    assert run(feed_get(url)).error is None


def test_ipv6_blocked_falls_back_to_ipv4(run, guard, servers):
    # IPV6_PRIOR: a refused IPv6 attempt still gets the usual IPv4 retry instead of failing at once
    guard.setattr(env, 'IPV6_PRIOR', True)
    guard.setattr(env, 'NETWORK_ALLOWLIST', ['127.0.0.1/32'])

    async def has_aaaa(*_, **__):
        class Answer:
            rrset = True
        return Answer()

    seen = []

    def recording_socket(addr_info):
        seen.append(addr_info[4][0])
        return guarded_socket(addr_info)

    guarded_socket = req._guarded_socket
    guard.setattr(req, 'resolve', has_aaaa)
    guard.setattr(req, '_guarded_socket', recording_socket)
    guard.setattr(aiohttp.connector, 'DefaultResolver', _DualStackResolver)
    assert run(feed_get(f'http://dual.example:{servers[0].port}/feed')).error is None
    assert seen == ['::1', '127.0.0.1']  # refused in IPv6, then fetched in IPv4 without a second IPv6 try


@pytest.fixture
def dead_proxy(guard):
    """R_PROXY pointing to a closed port on a private address: reaching it gives a proxy error."""
    with socket.socket() as s:
        s.bind(('127.0.0.1', 0))
        port = s.getsockname()[1]
    guard.setattr(req, 'PROXY', f'socks5://127.0.0.1:{port}')
    return guard


@pytest.mark.parametrize('host', ['127.0.0.1', '[::1]', 'localhost', 'a.localhost', 'localhost.',
                                  '0x7f000001',  # aiohttp itself refuses other legacy forms such as 127.1
                                  '[64:ff9b::a9fe:a9fe]'])
def test_proxy_target_refused(run, dead_proxy, host):
    with pytest.raises(PrivateNetworkError):
        run(get(f'http://{host}/feed'))


def test_proxy_itself_may_be_private(run, dead_proxy):
    # a public target goes to the private proxy: the attempt fails on the dead proxy, not on the guard
    with pytest.raises(Exception) as e:
        run(get('http://93.184.215.14/feed'))
    assert not isinstance(e.value, PrivateNetworkError)


@pytest.mark.parametrize('url, proxy, rdns', [
    ('socks5h://h:1', 'socks5://h:1', True),
    ('socks4a://u:socks4a@h:1', 'socks4://u:socks4a@h:1', True),  # only the scheme changes
    ('socks5://h:1', 'socks5://h:1', False),
    ('socks4://h:1', 'socks4://h:1', False),
    ('http://h:1', 'http://h:1', False),
    ('', None, False),
    (None, None, False),
])
def test_parse_proxy(run, url, proxy, rdns):
    assert req._parse_proxy(url) == (proxy, rdns)
    if proxy:  # python-socks accepts the result
        async def make():
            return req._GuardedProxyConnector.from_url(proxy, rdns=rdns or None)

        connector = run(make())
        assert connector._rdns is (rdns or None)
        run(connector.close())


@pytest.mark.parametrize('scheme, resolved_here', [
    ('socks5', False),  # remote DNS by default in python-socks
    ('http', False),  # CONNECT passes the name
    ('socks4', True),  # python-socks resolves the name here
])
async def test_proxy_target_names_are_only_resolved_where_the_proxy_does_not(guard, scheme, resolved_here):
    """Behind a proxy that resolves names itself, a local lookup would only leak the feed host to the local DNS."""
    lookups = []
    loop = asyncio.get_running_loop()
    getaddrinfo = loop.getaddrinfo

    async def recording_getaddrinfo(host, port, *args, **kwargs):
        if host != 'feed-host.example':
            return await getaddrinfo(host, port, *args, **kwargs)
        lookups.append(host)
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, '', ('10.0.0.1', port))]  # an internal address

    with socket.socket() as s:
        s.bind(('127.0.0.1', 0))
        port = s.getsockname()[1]
    guard.setattr(loop, 'getaddrinfo', recording_getaddrinfo)
    guard.setattr(req, 'PROXY', f'{scheme}://127.0.0.1:{port}')  # dead
    with pytest.raises(Exception) as e:
        await get('http://feed-host.example/feed')
    assert bool(lookups) is resolved_here
    assert isinstance(e.value, PrivateNetworkError) is resolved_here


def test_private_network_is_a_network_error_for_users(run, guard, servers):
    # in a multi-user bot, telling a refused internal name from an unknown one would map the internal network
    guard.setattr(env, 'MULTIUSER', True)
    wf = run(feed_get(str(servers[0].make_url('/feed'))))
    assert wf.error.error_name == 'network error' and wf.rss_d is None


def test_refusal_is_logged_loudly_once_per_host(run, guard, servers, caplog):
    guard.setattr(req, '_refused_hosts', set())
    url = str(servers[0].make_url('/feed'))
    with caplog.at_level(logging.DEBUG, logger='RSStT.web'):
        for _ in range(2):
            run(feed_get(url))
    refusals = [r for r in caplog.records if 'Refused to connect' in r.getMessage()]
    assert [r.levelno for r in refusals] == [logging.ERROR, logging.DEBUG]
    assert 'NETWORK_ALLOWLIST' in refusals[0].getMessage()
