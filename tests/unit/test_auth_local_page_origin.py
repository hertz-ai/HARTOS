"""core.auth_local.is_this_servers_page: the page this server served, or a
non-browser client on this machine, and nothing else.

The stricter sibling of is_safe_csrf_origin, for routes that hand out a
secret rather than change state (Nunba's /clipboard/latest).
is_safe_csrf_origin accepts any loopback host on any port, so a page another
program serves on this machine (a dev server on :3000, Jupyter on :8888)
passes it; this check wants the exact origin: scheme, host and port.  And the
Host must be one core.serve.local_server_names gives for the served port, the
DNS-rebinding barrier for a server with no server_names list of its own.

Nunba's routes.auth.require_this_machines_page imports it rather than
keeping its own copy (review of Nunba #102).
"""
from __future__ import annotations

import os
import sys

import pytest

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..'))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

PAGE = 'http://localhost:5000'


@pytest.fixture
def app():
    from flask import Flask
    return Flask(__name__)


def _check(app, base_url=PAGE, headers=None):
    """is_this_servers_page for a request to a server listening on 5000.
    SERVER_PORT is set rather than derived: werkzeug's test environ gives
    80 for an IPv6 base_url, where a real server gives its bound port."""
    from core.auth_local import is_this_servers_page
    with app.test_request_context('/secret', base_url=base_url,
                                  headers=headers or {},
                                  environ_overrides={'SERVER_PORT': '5000'}):
        return is_this_servers_page()


@pytest.mark.parametrize('base_url,headers', [
    (PAGE, {}),
    (PAGE, {'Origin': PAGE}),
    (PAGE, {'Referer': f'{PAGE}/local'}),
    (PAGE, {'Origin': 'HTTP://LOCALHOST:5000'}),
    ('http://127.0.0.1:5000', {'Origin': 'http://127.0.0.1:5000'}),
    ('http://[::1]:5000', {'Referer': 'http://[::1]:5000/local'}),
], ids=['no-browser-headers', 'own-origin', 'own-referer', 'own-origin-case',
        'own-127-origin', 'own-ipv6-referer'])
def test_its_own_page_and_a_non_browser_client_pass(app, base_url, headers):
    assert _check(app, base_url, headers) is True


@pytest.mark.parametrize('base_url,headers', [
    (PAGE, {'Origin': 'http://localhost:8888'}),
    (PAGE, {'Origin': 'http://127.0.0.1:5000'}),
    (PAGE, {'Origin': 'http://127.0.0.1:3000'}),
    (PAGE, {'Referer': 'http://localhost:8888/notebook'}),
    (PAGE, {'Origin': 'https://localhost:5000'}),
    (PAGE, {'Origin': 'https://evil.example'}),
    (PAGE, {'Origin': 'null'}),
    (PAGE, {'Origin': 'not a url'}),
    ('http://evil.example:5000', {'Referer': 'http://evil.example:5000/x'}),
    ('http://evil.example:5000', {}),
], ids=['other-localhost-port', 'other-loopback-spelling', 'other-127-port',
        'other-port-referer', 'other-scheme', 'foreign-site', 'opaque-origin',
        'malformed-origin', 'rebound-host-referer', 'rebound-host-no-referer'])
def test_any_other_origin_or_host_is_refused(app, base_url, headers):
    assert _check(app, base_url, headers) is False


def test_origin_is_read_before_referer(app):
    """A cross-origin fetch always sends Origin; a Referer naming this page
    must not outvote it."""
    assert _check(app, headers={'Origin': 'http://localhost:8888',
                                'Referer': f'{PAGE}/local'}) is False


def test_the_unix_socket_name_is_not_a_tcp_page(app):
    """core.serve.UNIX_SOCKET_SERVER_NAME is in local_server_names for every
    bind; with a port it is no name a TCP client of this port sends."""
    from core.serve import UNIX_SOCKET_SERVER_NAME
    assert _check(app, f'http://{UNIX_SOCKET_SERVER_NAME}:5000') is False


def test_is_safe_csrf_origin_still_accepts_another_loopback_port(app):
    """The two checks differ on purpose: state-changing routes keep the
    looser rule (any loopback page), secrets get this one."""
    from core.auth_local import is_safe_csrf_origin
    with app.test_request_context('/x', base_url=PAGE,
                                  headers={'Origin': 'http://localhost:8888'}):
        assert is_safe_csrf_origin() is True


def _over_the_shell_socket(app, headers):
    """is_this_servers_page for a request the HART OS shell proxied over the
    unix socket: no peer address and Host: UNIX_SOCKET_SERVER_NAME
    (liquid_ui_service.nunba_proxy), the browser's headers passed on."""
    from core.auth_local import is_this_servers_page
    from core.serve import UNIX_SOCKET_SERVER_NAME
    with app.test_request_context(
            '/secret', headers={'Host': UNIX_SOCKET_SERVER_NAME, **headers},
            environ_overrides={'REMOTE_ADDR': None}):
        from flask import request
        assert request.remote_addr is None
        assert request.host == UNIX_SOCKET_SERVER_NAME
        return is_this_servers_page()


@pytest.mark.parametrize('headers', [
    {'Origin': 'http://localhost:6800'},
    {'Referer': 'http://localhost:6800/local'},
    {'Origin': 'http://127.0.0.1:6800'},
], ids=['shell-origin', 'shell-referer', 'shell-127-origin'])
def test_a_page_behind_the_shell_proxy_is_refused_on_purpose(app, headers):
    """Review of HARTOS #179, item 1: the shell's origin cannot be told from
    another program's page here (the daemon is not given the shell's port,
    and the proxy drops the browser's Host), so it is refused.  Accepting it
    must be a deliberate change, with the shell's origin handed over first."""
    assert _over_the_shell_socket(app, headers) is False


def test_a_non_browser_caller_over_the_shell_socket_passes(app):
    """The shell's own calls send neither Origin nor Referer."""
    assert _over_the_shell_socket(app, {}) is True


# The header rule both checks share (_claimed_origin, review of HARTOS #179
# follow-up): Origin, else Referer, else nothing.  These cases pass on the
# head before _claimed_origin existed, and on it.

def _csrf(app, headers):
    from core.auth_local import is_safe_csrf_origin
    with app.test_request_context('/x', base_url=PAGE, headers=headers):
        return is_safe_csrf_origin()


@pytest.mark.parametrize('headers,expected', [
    ({}, True),
    ({'Origin': ''}, True),
    ({'Origin': '   ', 'Referer': '  '}, True),
    ({'Origin': 'http://localhost:8888'}, True),
    ({'Origin': 'https://evil.example'}, False),
    ({'Referer': 'http://localhost:8888/x'}, True),
    ({'Referer': 'https://evil.example/x'}, False),
    ({'Origin': 'https://evil.example', 'Referer': f'{PAGE}/local'}, False),
    ({'Origin': PAGE, 'Referer': 'https://evil.example/x'}, True),
    ({'Origin': '  ', 'Referer': 'https://evil.example/x'}, False),
    ({'Origin': '  ', 'Referer': f'{PAGE}/local'}, True),
    ({'Origin': '  https://evil.example  '}, False),
], ids=['none', 'empty-origin', 'blank-both', 'loopback-origin', 'foreign-origin',
        'loopback-referer', 'foreign-referer', 'origin-beats-good-referer',
        'origin-beats-bad-referer', 'blank-origin-bad-referer',
        'blank-origin-good-referer', 'padded-foreign-origin'])
def test_is_safe_csrf_origin_reads_origin_then_referer(app, headers, expected):
    assert _csrf(app, headers) is expected


@pytest.mark.parametrize('headers,expected', [
    ({'Origin': ''}, True),
    ({'Origin': '   ', 'Referer': '  '}, True),
    ({'Origin': PAGE, 'Referer': 'http://localhost:8888/x'}, True),
    ({'Origin': '  ', 'Referer': 'http://localhost:8888/x'}, False),
    ({'Origin': '  ', 'Referer': f'{PAGE}/local'}, True),
    ({'Origin': f'  {PAGE}  '}, True),
], ids=['empty-origin', 'blank-both', 'origin-beats-bad-referer',
        'blank-origin-bad-referer', 'blank-origin-good-referer', 'padded-own-origin'])
def test_is_this_servers_page_reads_origin_then_referer(app, headers, expected):
    assert _check(app, headers=headers) is expected


def test_claimed_origin(app):
    from core.auth_local import _claimed_origin
    cases = [
        ({}, ''),
        ({'Origin': ' http://a:1 ', 'Referer': 'http://b:2/x'}, 'http://a:1'),
        ({'Origin': ' ', 'Referer': ' http://b:2/x '}, 'http://b:2/x'),
        ({'Referer': 'http://b:2/x'}, 'http://b:2/x'),
        ({'Origin': ' ', 'Referer': ' '}, ''),
    ]
    for headers, expected in cases:
        with app.test_request_context('/x', headers=headers):
            assert _claimed_origin() == expected, headers


def test_origin_of_parser():
    from core.auth_local import _origin_of
    assert _origin_of('http://localhost:5000/local?q=1') == 'http://localhost:5000'
    assert _origin_of('HTTP://LocalHost:5000') == 'http://localhost:5000'
    assert _origin_of('http://[::1]:5000/x') == 'http://[::1]:5000'
    assert _origin_of('null') == ''
    assert _origin_of('') == ''
    assert _origin_of('not a url') == ''
