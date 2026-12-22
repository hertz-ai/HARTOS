"""A phone's cloud API call answered by its own desktop over the device link
(integrations.mobile_adapter).

The phone sends the call it would send the cloud as an ``api_request`` on
'dispatch': method, the cloud URL, the device token, headers and body.  A row
in aliases.ALIASES maps that cloud call to the desktop's own route; the
adapter runs the route in-process through the desktop's API gate as a remote
caller, so the gate's device rules hold (the owner's grant, the body's
user_id = the token's).  A call no row covers is ``not_here`` at once and the
phone sends it to the cloud.

Real handshake, real receive loop, real gate (security.middleware), real
consent rows; the host app is a small Flask app standing in for Nunba's.
"""
import base64
import json
import os
import sys
import threading
import types
from unittest.mock import MagicMock, patch

os.environ['HEVOLVE_DB_PATH'] = ':memory:'

import pytest  # noqa: E402
from flask import Flask, g, jsonify, request  # noqa: E402

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__)))))

from core.peer_link.channels import device_may_receive, device_may_send  # noqa: E402
from core.peer_link.link import LinkState, PeerLink, TrustLevel  # noqa: E402
from core.peer_link.link_manager import get_link_manager  # noqa: E402
from integrations.mobile_adapter import adapter, aliases  # noqa: E402
from security.middleware import _apply_api_auth  # noqa: E402
from tests.unit.module_swap import swap_modules  # noqa: E402
from tests.unit.test_device_access_gate import Phone  # noqa: E402
from tests.unit.test_desktop_socket_gate import _BOOT_STEPS  # noqa: E402
from tests.unit.test_peer_link_device_links import (  # noqa: E402,F401
    _accept, _allow, _desktop, _hello, _install_real_verifier, phone,
)

PHONE_USER = '40021'


class _Socket:
    """Feeds frames to the real receive loop, then holds the socket open
    until the link has answered (or a short wait passes), then drops."""

    def __init__(self, frames, expect_reply=True):
        self.frames = [json.dumps(f) for f in frames]
        self.sent = []
        self.replied = threading.Event()
        self.expect_reply = expect_reply

    def recv(self, timeout=None):
        if self.frames:
            return self.frames.pop(0)
        self.replied.wait(5 if self.expect_reply else 0.3)
        raise ConnectionResetError('done')

    def send(self, data):
        frame = json.loads(data.decode('utf-8') if isinstance(data, bytes) else data)
        self.sent.append(frame)
        if frame.get('re'):
            self.replied.set()

    def close(self):
        pass


def _serve(link, frames, expect_reply=True):
    """Run the link's real receive loop over ``frames``; return the frames
    the desktop sent back."""
    sock = _Socket(frames, expect_reply)
    link._ws = sock
    link._state = LinkState.CONNECTED
    link._receive_loop()
    return sock.sent

CLOUD = 'azurekong.hertzai.com'
ROW = aliases.Alias('POST', CLOUD, '/db/getprompt_userid', '/prompts/mine')
PREFIX = aliases.Alias('GET', 'mailer.hertzai.com', '/api/v1/books/', '/books/')


def _host_app():
    app = Flask('desktop')

    @app.route('/prompts/mine', methods=['POST'])
    def mine():
        return jsonify({'user': (getattr(g, 'jwt_payload', None) or {}).get('user_id'),
                        'auth': getattr(g, 'auth_source', None),
                        'asked': request.get_json(silent=True)})

    @app.route('/books/<book_id>/pages')
    def pages(book_id):
        return jsonify({'book': book_id, 'page': request.args.get('page')})

    @app.route('/big', methods=['POST'])
    def big():
        return 'x' * 2048
    _apply_api_auth(app)
    return app


@pytest.fixture(autouse=True)
def _no_host_app_after():
    yield
    adapter.set_host_app(None)


@pytest.fixture
def desktop_app(monkeypatch):
    monkeypatch.setenv('NUNBA_BUNDLED', '1')
    monkeypatch.setenv('HEVOLVE_NODE_TIER', 'flat')
    for name in ('HEVOLVE_API_KEY', 'TRUSTED_PROXY', 'NUNBA_CI'):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(aliases, 'ALIASES', (ROW, PREFIX))
    app = _host_app()
    secrets = {'security.secrets_manager': types.SimpleNamespace(get_secret=lambda name: '')}
    with swap_modules(secrets):
        assert adapter.install(app)
        yield app
    adapter.set_host_app(None)


def _device_link(phone):
    _allow(phone)
    _install_real_verifier()
    return _accept(_hello(phone, phone.token()))


def _api(phone, url, method='POST', body=None, token=None):
    raw = json.dumps(body).encode() if body is not None else b''
    return {'type': 'api_request', 'method': method, 'url': url,
            'device_token': phone.token() if token is None else token,
            'headers': {'Content-Type': 'application/json'},
            'body_b64': base64.b64encode(raw).decode()}


def _ask(link, d, rid='a-1', expect_reply=True):
    sent = _serve(link, [{'ch': 'dispatch', 'id': rid, 'rq': 1, 'd': d}], expect_reply)
    return [f['d'] for f in sent if f.get('re') == rid]


def _body(reply):
    return json.loads(base64.b64decode(reply['body_b64']))


def test_a_phone_may_send_its_api_requests_on_dispatch_and_nothing_else_there():
    """One door from a phone to its desktop: an api_request, as a request.
    The chat_request door it replaced is shut, and device_control (embedded
    nodes act on it on this channel) never opens to a phone."""
    assert device_may_send('dispatch', {'type': 'api_request'})
    assert not device_may_send('dispatch', {'type': 'chat_request'})
    assert not device_may_send('dispatch', {'type': 'device_control'})
    assert not device_may_send('dispatch', {'type': 'agent_task'})
    assert not device_may_send('dispatch', {})
    assert not device_may_send('dispatch', b'binary')
    assert not device_may_send('dispatch')
    assert not device_may_receive('dispatch')
    assert device_may_send('control')
    assert not device_may_send('compute', {'type': 'api_request'})


def test_a_phones_chat_request_starts_nothing_and_gets_no_reply(desktop_app, phone):
    link = _device_link(phone)
    turns = []
    get_link_manager().register_channel_handler('dispatch', lambda ch, d, p: turns.append(d) or {'x': 1})
    frame = {'type': 'chat_request', 'payload': {'text': 'teach me fractions', 'prompt_id': 54}}
    assert _ask(link, frame, expect_reply=False) == []
    assert turns == []


def test_a_phones_cloud_call_runs_the_desktops_own_route_as_the_phones_user(desktop_app, phone):
    link = _device_link(phone)
    replies = _ask(link, _api(phone, f'https://{CLOUD}/db/getprompt_userid',
                              body={'user_id': PHONE_USER, 'page': 1}))
    assert len(replies) == 1
    reply = replies[0]
    assert reply['type'] == 'api_reply' and reply['status'] == 200
    assert reply['content_type'].startswith('application/json')
    assert _body(reply) == {'user': PHONE_USER, 'auth': 'device',
                            'asked': {'user_id': PHONE_USER, 'page': 1}}


def test_a_prefix_row_carries_the_rest_of_the_path_and_the_query(desktop_app, phone):
    link = _device_link(phone)
    reply = _ask(link, _api(phone, 'https://mailer.hertzai.com/api/v1/books/b7/pages?page=3',
                            method='GET'))[0]
    assert reply['status'] == 200
    assert _body(reply) == {'book': 'b7', 'page': '3'}


def test_a_call_no_row_covers_is_not_here_at_once(desktop_app, phone):
    link = _device_link(phone)
    for url in (f'https://{CLOUD}/db/create_prompt',
                'https://elsewhere.example/db/getprompt_userid',
                'https://mailer.hertzai.com/api/v1/books/../../admin/x'):
        assert _ask(link, _api(phone, url, body={'user_id': PHONE_USER})) == [
            {'type': 'api_reply', 'not_here': True}]


def test_the_gate_still_decides_a_body_naming_another_user_is_refused(desktop_app, phone):
    link = _device_link(phone)
    reply = _ask(link, _api(phone, f'https://{CLOUD}/db/getprompt_userid',
                            body={'user_id': '99999'}))[0]
    assert reply['status'] == 403


def test_another_users_token_on_this_link_is_refused(desktop_app, phone):
    link = _device_link(phone)
    other = Phone(user_id='50050', username='Other')
    _allow(other)
    reply = _ask(link, _api(phone, f'https://{CLOUD}/db/getprompt_userid',
                            body={'user_id': '50050'}, token=other.token()))[0]
    assert reply['status'] == 403


def test_a_body_or_a_reply_too_big_for_the_link_stays_on_the_cloud(desktop_app, phone, monkeypatch):
    monkeypatch.setattr(aliases, 'ALIASES', (ROW, aliases.Alias('POST', CLOUD, '/big', '/big')))
    assert adapter.install(desktop_app)
    monkeypatch.setattr(adapter, 'MAX_BODY_BYTES', 1024)
    link = _device_link(phone)
    assert _ask(link, _api(phone, f'https://{CLOUD}/db/getprompt_userid',
                           body={'user_id': PHONE_USER, 'pad': 'y' * 2000})) == [
        {'type': 'api_reply', 'not_here': True}]
    assert _ask(link, _api(phone, f'https://{CLOUD}/big', body={'user_id': PHONE_USER}),
                rid='a-2') == [{'type': 'api_reply', 'not_here': True}]


def test_a_nodes_api_request_is_not_answered(desktop_app):
    node = PeerLink('node-7', '10.0.0.7:6777', TrustLevel.PEER)
    node._state = LinkState.CONNECTED
    get_link_manager()._links['node-7'] = node
    for channel, handlers in get_link_manager()._channel_handlers.items():
        for h in handlers:
            node.on_message(channel, h)
    d = {'type': 'api_request', 'method': 'POST', 'url': f'https://{CLOUD}/db/getprompt_userid'}
    assert _ask(node, d, expect_reply=False) == []


def test_a_row_whose_route_this_desktop_lacks_is_neither_claimed_nor_answered(
        desktop_app, phone, monkeypatch):
    """Standalone HARTOS has none of Nunba's routes: a row naming one is not
    in the handshake, and a phone that sends the call anyway hears
    not_here at once instead of a 404 from this desktop."""
    absent = aliases.Alias('POST', CLOUD, '/chat/teachme2', '/chat/teachme2')
    wrong_method = aliases.Alias('GET', CLOUD, '/db/getprompt_userid', '/prompts/mine')
    no_prefix = aliases.Alias('GET', 'mailer.hertzai.com', '/api/v1/shelves/', '/shelves/')
    monkeypatch.setattr(aliases, 'ALIASES', (ROW, absent, wrong_method, no_prefix, PREFIX))
    assert adapter.install(desktop_app)
    assert PeerLink._get_local_capabilities()['mobile_paths'] == [
        f'POST {CLOUD} /db/getprompt_userid 15', 'GET mailer.hertzai.com /api/v1/books/ 15']
    link = _device_link(phone)
    assert _ask(link, _api(phone, f'https://{CLOUD}/chat/teachme2',
                           body={'user_id': PHONE_USER})) == [
        {'type': 'api_reply', 'not_here': True}]
    assert _ask(link, _api(phone, f'https://{CLOUD}/db/getprompt_userid', method='GET'),
                rid='a-2') == [{'type': 'api_reply', 'not_here': True}]
    assert _ask(link, _api(phone, f'https://{CLOUD}/db/getprompt_userid',
                           body={'user_id': PHONE_USER}), rid='a-3')[0]['status'] == 200


def test_boot_claims_a_route_the_consumer_registered_during_boot(monkeypatch):
    """Nunba's routes are on the app by the time the adapter is installed:
    a row for a route registered in a boot route step is claimed."""
    import hartos.hartos_bootstrap as hb
    monkeypatch.setenv('HEVOLVE_NODE_TIER', 'flat')
    monkeypatch.setattr(hb, '_BOOTSTRAP_DONE', hb._BOOTSTRAP_DONE)
    monkeypatch.setattr(aliases, 'ALIASES', (
        aliases.Alias('POST', CLOUD, '/chat/teachme2', '/chat/teachme2'),))

    def consumer_routes(app, cfg):
        app.add_url_rule('/chat/teachme2', 'teachme2', lambda: {'ok': True},
                         methods=['POST'])

    stubs = {s: MagicMock() for s in _BOOT_STEPS
             if s not in ('_run_consumer_hook', '_install_mobile_adapter')}
    secrets = {'security.secrets_manager': types.SimpleNamespace(get_secret=lambda name: '')}
    with swap_modules(secrets), patch.multiple(hb, **stubs),             patch.object(hb, '_run_consumer_hook', side_effect=consumer_routes):
        hb._run_bootstrap(Flask('nunba'), {})
    caps = PeerLink._get_local_capabilities()
    assert caps['mobile_paths'] == [f'POST {CLOUD} /chat/teachme2 15']
    assert 'api_request' in caps['device_requests']


def test_central_answers_no_phone_api_call(monkeypatch):
    import hartos.hartos_bootstrap as hb
    monkeypatch.setattr(aliases, 'ALIASES', (ROW,))
    with patch('security.key_delegation.get_node_tier', return_value='central'):
        hb._install_mobile_adapter(_host_app())
    caps = PeerLink._get_local_capabilities()
    assert 'mobile_paths' not in caps
    assert 'api_request' not in caps.get('device_requests', [])


def test_a_phones_call_is_a_foreground_turn_on_the_desktop(monkeypatch, phone):
    """Background agents yield to a turn the desktop's foreground rule counts
    (core.foreground.mark_view, the wrapper Nunba's teach / custom-bot routes
    carry).  The rule asks dispatch.is_genuine_user_request about the
    request's id; the stand-in check below reads the id the way
    hart_intelligence_entry's registered check does (header, then body).  The
    phone's teach body names no request_id, and its turn must still count."""
    from core import foreground
    from integrations.agent_engine.dispatch import is_genuine_user_request
    monkeypatch.setenv('NUNBA_BUNDLED', '1')
    monkeypatch.setenv('HEVOLVE_NODE_TIER', 'flat')
    for name in ('HEVOLVE_API_KEY', 'TRUSTED_PROXY', 'NUNBA_CI'):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(aliases, 'ALIASES', (
        aliases.Alias('POST', CLOUD, '/chat/teachme2', '/chat/teachme2', aliases.CHAT_WAIT_S),))
    app = Flask('nunba')
    seen = []

    def teach():
        seen.append(foreground.foreground_active())
        return jsonify({'text': 'ok'})
    app.add_url_rule('/chat/teachme2', 'teachme2', foreground.mark_view(teach), methods=['POST'])
    _apply_api_auth(app)

    def genuine():
        rid = (request.headers.get('X-HARTOS-Request-ID')
               or (request.get_json(silent=True) or {}).get('request_id'))
        return is_genuine_user_request(rid)
    monkeypatch.setattr(foreground, '_genuine_check', genuine)
    secrets = {'security.secrets_manager': types.SimpleNamespace(get_secret=lambda name: '')}
    with swap_modules(secrets):
        assert adapter.install(app)
        link = _device_link(phone)
        body = {'text': ['teach me fractions'], 'user_id': int(PHONE_USER), 'conversation_id': 'msg-1'}
        reply = _ask(link, _api(phone, f'https://{CLOUD}/chat/teachme2', body=body))[0]
    assert reply['status'] == 200
    assert seen == [True]


def test_the_handshake_names_what_this_desktop_answers(desktop_app):
    caps = PeerLink._get_local_capabilities()
    assert 'api_request' in caps['device_requests']
    assert caps['mobile_paths'] == [f'POST {CLOUD} /db/getprompt_userid 15',
                                    'GET mailer.hertzai.com /api/v1/books/ 15']


def test_a_phones_teach_and_custom_bot_turns_run_the_desktops_own_routes(monkeypatch, phone):
    """The shipped rows: the phone's Teach Yourself and custom-bot calls run
    this desktop's routes for central's contract, as the phone's user, the
    body as sent; the handshake names them with a chat turn's wait."""
    monkeypatch.setenv('NUNBA_BUNDLED', '1')
    monkeypatch.setenv('HEVOLVE_NODE_TIER', 'flat')
    for name in ('HEVOLVE_API_KEY', 'TRUSTED_PROXY', 'NUNBA_CI'):
        monkeypatch.delenv(name, raising=False)
    app = Flask('nunba')
    seen = []

    def turn(kind):
        def view():
            seen.append((kind, request.get_json(), getattr(g, 'auth_source', None)))
            return jsonify({'text': f'{kind} answer', 'request_id': 'r-1'})
        return view
    app.add_url_rule('/chat/teachme2', 'teachme2', turn('teach'), methods=['POST'])
    app.add_url_rule('/chat/custom_gpt', 'custom_gpt', turn('custom'), methods=['POST'])
    _apply_api_auth(app)
    # HARTOS's own app is this one (no /prompts): the agent-list row is not claimed here.
    monkeypatch.setitem(sys.modules, 'hart_intelligence', types.SimpleNamespace(app=app))
    secrets = {'security.secrets_manager': types.SimpleNamespace(get_secret=lambda name: '')}
    with swap_modules(secrets):
        assert adapter.install(app)
        assert PeerLink._get_local_capabilities()['mobile_paths'] == [
            f'POST {CLOUD} /chat/teachme2 1200', f'POST {CLOUD} /chat/custom_gpt 1200']
        link = _device_link(phone)
        teach = {'text': ['teach me fractions'], 'user_id': int(PHONE_USER), 'teacher_avatar_id': 7}
        reply = _ask(link, _api(phone, f'https://{CLOUD}/chat/teachme2', body=teach))[0]
        assert reply['status'] == 200 and _body(reply) == {'text': 'teach answer', 'request_id': 'r-1'}
        custom = {'text': 'hi', 'user_id': int(PHONE_USER), 'prompt_id': 60834540771}
        reply = _ask(link, _api(phone, f'https://{CLOUD}/chat/custom_gpt', body=custom), rid='a-2')[0]
        assert reply['status'] == 200 and _body(reply)['text'] == 'custom answer'
    assert seen == [('teach', teach, 'device'), ('custom', custom, 'device')]


def test_a_phone_past_its_request_slots_hears_busy_at_once(desktop_app, phone):
    """N1: a device request past the link's slots is answered 'busy' at
    once -- the phone goes to the cloud -- never dropped unanswered."""
    link = _device_link(phone)
    link._request_slots = threading.BoundedSemaphore(1)
    link._request_slots.acquire()
    replies = _ask(link, _api(phone, f'https://{CLOUD}/db/getprompt_userid',
                              body={'user_id': PHONE_USER}))
    assert replies == [{'type': 'busy'}]


def test_a_node_past_its_request_slots_still_hears_nothing(desktop_app):
    """'busy' is a phone's: a node's callers read any reply as an answer and
    keep their own timeout and fallback, so a node past its slots is dropped
    as before."""
    node = PeerLink('node-7', '10.0.0.7:6777', TrustLevel.PEER)
    node._request_slots = threading.BoundedSemaphore(1)
    node._request_slots.acquire()
    node.on_message('dispatch', lambda ch, data, peer: {'ok': True})
    assert _ask(node, {'type': 'agent_task'}, expect_reply=False) == []


def test_an_encoded_dot_dot_never_walks_out_of_a_prefix_row(desktop_app, phone, monkeypatch):
    """The desktop decodes the path before it routes, so '%2e%2e' is '..' to
    the route a prefix row reaches: an encoded walk out of the prefix is
    not_here like a plain one, and the route never runs."""
    files = aliases.Alias('GET', 'mailer.hertzai.com', '/api/v1/files/', '/files/')
    got = []

    @desktop_app.route('/files/<path:rest>')
    def file_view(rest):
        got.append(rest)
        return jsonify({'rest': rest})
    monkeypatch.setattr(aliases, 'ALIASES', (ROW, files))
    assert adapter.install(desktop_app)
    link = _device_link(phone)
    for n, rest in enumerate(('a/%2e%2e/%2e%2e/admin', '%2E%2E/x', '..%2fadmin',
                              'a/%2e/b', 'a%2f%2fb', '..%5cadmin')):
        assert _ask(link, _api(phone, f'https://mailer.hertzai.com/api/v1/files/{rest}',
                               method='GET'), rid=f'w-{n}') == [
            {'type': 'api_reply', 'not_here': True}], rest
    assert got == []
    reply = _ask(link, _api(phone, 'https://mailer.hertzai.com/api/v1/files/a/b.txt',
                            method='GET'), rid='ok')[0]
    assert reply['status'] == 200 and _body(reply) == {'rest': 'a/b.txt'}


def test_each_phone_has_its_own_rate_budget_on_the_desktop(desktop_app, phone, monkeypatch):
    """A limiter keyed by the caller's address charges each phone its own
    budget, as each phone's own address did over HTTP: one phone past its
    limit leaves another of the same person's phones answered."""
    from security import rate_limiter_redis
    monkeypatch.setattr(rate_limiter_redis.RedisRateLimiter, '_init_redis', lambda self: None)
    monkeypatch.setattr(rate_limiter_redis, '_limiter', rate_limiter_redis.RedisRateLimiter())
    limit, _ = rate_limiter_redis.RedisRateLimiter.LIMITS['shell_power']

    @desktop_app.route('/power', methods=['POST'])
    @rate_limiter_redis.rate_limit('shell_power')
    def power():
        return jsonify({'ok': True})
    monkeypatch.setattr(aliases, 'ALIASES', (ROW, aliases.Alias('POST', CLOUD, '/power', '/power')))
    assert adapter.install(desktop_app)
    tablet = Phone(user_id=PHONE_USER, username='Sathish')

    def call(device, link, rid):
        return _ask(link, _api(device, f'https://{CLOUD}/power',
                               body={'user_id': PHONE_USER}), rid=rid)[0]['status']
    first = _device_link(phone)
    assert [call(phone, first, f'p-{n}') for n in range(limit + 1)] == [200] * limit + [429]
    second = _device_link(tablet)
    assert call(tablet, second, 't-0') == 200


def test_a_phones_agent_photo_runs_the_desktops_avatar_upload_and_its_id_reaches_the_phone(
        monkeypatch, phone):
    """Live 2026-12-01 (owner's Rumi, made on the Pad): the photo step's upload (Android
    Image_Upload_Api: POST https://azurekong.hertzai.com/makeit/upload_image/, multipart image,
    user_id, vtoonify, request_id, name) answered "being generated", and central recorded no
    avatar for the account (its newest is from Jan 2025), so the agent spoke with the default
    face.  The desktop's /upload/image is MakeItTalk's canonical equivalent (Nunba
    routes/upload_routes.py: "replaces MakeItTalk /upload_image/"): this row runs it as the
    phone's user with the multipart body as sent, and its reply -- the "response" the phone's
    ImageResponse reads, with the teacher_avatar_id it names -- is the phone's reply."""
    monkeypatch.setenv('NUNBA_BUNDLED', '1')
    monkeypatch.setenv('HEVOLVE_NODE_TIER', 'flat')
    for name in ('HEVOLVE_API_KEY', 'TRUSTED_PROXY', 'NUNBA_CI'):
        monkeypatch.delenv(name, raising=False)
    url = f'https://{CLOUD}/makeit/upload_image/'
    assert aliases.resolve('POST', url) == '/upload/image'
    app = Flask('nunba')
    got = []

    def upload_image():
        got.append((request.files['image'].read(), request.form.to_dict(),
                    getattr(g, 'auth_source', None)))
        return jsonify({'response': 'Avatar uploaded successfully', 'teacher_avatar_id': 1000000029,
                        'request_id': request.form.get('request_id')})
    app.add_url_rule('/upload/image', 'upload_image', upload_image, methods=['POST'])
    _apply_api_auth(app)
    boundary = 'b0undary'
    png = b'\x89PNG\r\n\x1a\n' + bytes(range(64))
    body = (f'--{boundary}\r\nContent-Disposition: form-data; name="image"; filename="c.jpg"\r\n'
            f'Content-Type: */*\r\n\r\n').encode() + png + (
            f'\r\n--{boundary}\r\nContent-Disposition: form-data; name="request_id"\r\n\r\nr-1'
            f'\r\n--{boundary}\r\nContent-Disposition: form-data; name="name"\r\n\r\nRumi'
            f'\r\n--{boundary}--\r\n').encode()
    frame = {'type': 'api_request', 'method': 'POST', 'url': url,
             'device_token': phone.token(),
             'headers': {'Content-Type': f'multipart/form-data; boundary={boundary}'},
             'body_b64': base64.b64encode(body).decode()}
    secrets = {'security.secrets_manager': types.SimpleNamespace(get_secret=lambda name: '')}
    with swap_modules(secrets):
        assert adapter.install(app)
        assert f'POST {CLOUD} /makeit/upload_image/ 15' in \
            PeerLink._get_local_capabilities()['mobile_paths']
        link = _device_link(phone)
        replies = _ask(link, frame)
    assert len(replies) == 1 and replies[0]['status'] == 200, replies
    reply = json.loads(base64.b64decode(replies[0]['body_b64']))
    assert reply['response'] and reply['teacher_avatar_id'] == 1000000029
    assert got and got[0][0] == png and got[0][1] == {'request_id': 'r-1', 'name': 'Rumi'}


def test_a_phones_camera_frame_runs_the_desktops_frame_route_and_its_204_reaches_the_phone(
        monkeypatch, phone):
    """The shipped row for the phone's camera frames (Android
    DesktopCameraFrames): POST https://azurekong.hertzai.com/api/vision/frame
    ?user_id=&channel=camera with a JPEG body runs this desktop's own
    /api/vision/frame (Nunba vision_frame_ingest, stood in for here) as the
    phone's user, query and bytes as sent; its 204 with no body is the
    phone's reply (DesktopCameraFrames reads a 2xx as taken).  The handshake
    names the row with a frame's 5 s wait."""
    monkeypatch.setenv('NUNBA_BUNDLED', '1')
    monkeypatch.setenv('HEVOLVE_NODE_TIER', 'flat')
    for name in ('HEVOLVE_API_KEY', 'TRUSTED_PROXY', 'NUNBA_CI'):
        monkeypatch.delenv(name, raising=False)
    url = f'https://{CLOUD}/api/vision/frame?user_id={PHONE_USER}&channel=camera'
    assert aliases.resolve('POST', url) == \
        f'/api/vision/frame?user_id={PHONE_USER}&channel=camera'
    app = Flask('nunba')
    got = []

    def vision_frame_ingest():
        got.append((request.args.to_dict(), request.get_data(), request.content_type,
                    getattr(g, 'auth_source', None)))
        return '', 204
    app.add_url_rule('/api/vision/frame', 'vision_frame_ingest', vision_frame_ingest,
                     methods=['POST'])
    _apply_api_auth(app)
    jpeg = b'\xff\xd8\xff\xe0' + bytes(range(256)) + b'\xff\xd9'
    frame = {'type': 'api_request', 'method': 'POST', 'url': url,
             'device_token': phone.token(), 'headers': {'Content-Type': 'image/jpeg'},
             'body_b64': base64.b64encode(jpeg).decode()}
    # HARTOS's own app is this one (no /prompts): the agent-list row is not claimed here.
    monkeypatch.setitem(sys.modules, 'hart_intelligence', types.SimpleNamespace(app=app))
    secrets = {'security.secrets_manager': types.SimpleNamespace(get_secret=lambda name: '')}
    with swap_modules(secrets):
        assert adapter.install(app)
        assert PeerLink._get_local_capabilities()['mobile_paths'] == [
            f'POST {CLOUD} /api/vision/frame 5']
        link = _device_link(phone)
        replies = _ask(link, frame)
    assert len(replies) == 1
    assert replies[0]['type'] == 'api_reply'
    assert replies[0]['status'] == 204 and replies[0]['body_b64'] == ''
    assert got == [({'user_id': PHONE_USER, 'channel': 'camera'}, jpeg, 'image/jpeg', 'device')]


def test_a_phones_agent_list_and_each_portrait_come_from_its_desktop(monkeypatch, phone):
    """Owner 12-02: the tablet showed the stock face on every agent, because its list (Android
    GridViewFragment.getCustomChats: GET https://mailer.hertzai.com/getprompt_userid/) came
    from central, which records no avatar made on a desktop.  Two rows send the list and each
    portrait to the desktop over the device link, so they reach the phone on the LAN, on the relay
    and with no internet: the list the desktop's page shows (/prompts: her agents there merged with
    her cloud-side ones; owner 12-02 "when linked hybrid just like desktop, when not linked only
    central"), and the portrait file it names (cloud_url_for hands out the /uploads/ row's cloud
    URL, which resolves back)."""
    monkeypatch.setenv('NUNBA_BUNDLED', '1')
    monkeypatch.setenv('HEVOLVE_NODE_TIER', 'flat')
    for name in ('HEVOLVE_API_KEY', 'TRUSTED_PROXY', 'NUNBA_CI'):
        monkeypatch.delenv(name, raising=False)
    portrait = cloud_url = aliases.cloud_url_for('/uploads/avatars/7ec_Rumi.png')
    assert portrait == f'https://{CLOUD}/uploads/avatars/7ec_Rumi.png'
    list_url = f'https://{aliases.MAILER}/getprompt_userid/?user_id={PHONE_USER}'   # the door's own user
    assert aliases.resolve('GET', list_url) == f'/prompts?user_id={PHONE_USER}'  # the page's own, hybrid list
    assert aliases.resolve('GET', cloud_url) == '/uploads/avatars/7ec_Rumi.png'
    app = Flask('nunba')
    png = b'\x89PNG\r\n\x1a\n' + bytes(range(32))

    def agent_list():
        return jsonify([{'prompt_id': '368', 'name': 'Rumi', 'teacher_avatar_id': 1000000051,
                         'image_url': portrait, 'teacher_image_url': portrait,
                         'user': request.args.get('user_id')}])

    def serve_upload(filepath):
        return (png, 200, {'Content-Type': 'image/png'}) if filepath == 'avatars/7ec_Rumi.png' \
            else ('', 404)
    app.add_url_rule('/prompts', 'get_prompts', agent_list, methods=['GET'])
    app.add_url_rule('/uploads/<path:filepath>', 'serve_upload', serve_upload, methods=['GET'])
    _apply_api_auth(app)
    # The list row runs on HARTOS's own app (aliases.HARTOS): here one app is both, as when
    # HARTOS runs alone; the two-app case is test_a_phones_agent_list_is_hartos_own_array...
    monkeypatch.setitem(sys.modules, 'hart_intelligence', types.SimpleNamespace(app=app))
    secrets = {'security.secrets_manager': types.SimpleNamespace(get_secret=lambda name: '')}
    with swap_modules(secrets):
        assert adapter.install(app)
        paths = PeerLink._get_local_capabilities()['mobile_paths']
        assert f'GET {aliases.MAILER} /getprompt_userid/ 15' in paths
        assert f'GET {CLOUD} /uploads/ 15' in paths
        link = _device_link(phone)
        listed = _ask(link, {'type': 'api_request', 'method': 'GET', 'url': list_url,
                             'device_token': phone.token(), 'headers': {}, 'body_b64': ''}, rid='a-1')
        face = _ask(link, {'type': 'api_request', 'method': 'GET', 'url': portrait,
                           'device_token': phone.token(), 'headers': {}, 'body_b64': ''}, rid='a-2')
    assert listed[0]['status'] == 200, listed
    rows = json.loads(base64.b64decode(listed[0]['body_b64']))
    assert rows[0]['user'] == PHONE_USER and rows[0]['teacher_image_url'] == portrait
    assert face[0]['status'] == 200 and base64.b64decode(face[0]['body_b64']) == png


def test_a_path_no_row_serves_gets_no_cloud_url():
    """A caller hands out nothing the phone cannot reach: no row, no URL; nothing walks out of a
    prefix (the same _safe rule resolve uses)."""
    assert aliases.cloud_url_for('/api/admin/secret') is None
    assert aliases.cloud_url_for('/uploads/../data/secret.json') is None
    assert aliases.cloud_url_for('uploads/avatars/x.png') is None
    assert aliases.cloud_url_for('/uploads/avatars/x.png', method='POST') is None
    for path in ('/uploads/avatars/x.png', '/prompts'):
        assert aliases.resolve('GET', aliases.cloud_url_for(path)) == path


# ── A row HARTOS's own app answers (rv_5552 F1, 12-02) ──────────────────────
# On a Nunba desktop the host app is Nunba's, whose /prompts is its own page view
# (chatbot_routes.get_prompts_route) answering an object; the phone parses an array
# (GetPromptListApi), so one row of that object failed its whole list, and HARTOS's
# device branch (get_prompts: the id filter, the portraits, the hybrid merge) never ran.
# A row naming app='hartos' runs on HARTOS's own app (core.safe_hartos_attr), through
# that app's own gate as the remote device: one gate, one decision.

HARTOS_ROW = aliases.Alias('GET', aliases.MAILER, '/getprompt_userid/', '/prompts',
                           aliases.SHORT_WAIT_S, aliases.HARTOS)
LIST_URL = f'https://{aliases.MAILER}/getprompt_userid/?user_id={PHONE_USER}'


def _nunba_host():
    """Nunba's app: its own /prompts answers an object (its page's contract)."""
    host = Flask('nunba')
    host.calls = []

    @host.route('/prompts')
    def nunba_page():
        host.calls.append(request.full_path)
        return jsonify({'prompts': [{'id': 'local_assistant'}], 'success': True})
    _apply_api_auth(host)
    return host


def _hartos_app():
    """HARTOS's own app: /prompts answers the array get_prompts does, behind its full
    security middleware (headers, CORS, CSRF, host validation, the API gate)."""
    from security.middleware import apply_security_middleware
    hartos = Flask('hartos')
    hartos.seen = []

    @hartos.route('/prompts')
    def get_prompts():
        hartos.seen.append((getattr(g, 'auth_source', None),
                            (getattr(g, 'jwt_payload', None) or {}).get('user_id')))
        return jsonify([{'prompt_id': '368', 'name': 'Rumi'}])
    apply_security_middleware(hartos)
    return hartos


@pytest.fixture
def two_apps(monkeypatch):
    monkeypatch.setenv('NUNBA_BUNDLED', '1')
    monkeypatch.setenv('HEVOLVE_NODE_TIER', 'flat')
    for name in ('HEVOLVE_API_KEY', 'TRUSTED_PROXY', 'NUNBA_CI'):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(aliases, 'ALIASES', (HARTOS_ROW,))
    host, hartos = _nunba_host(), _hartos_app()
    monkeypatch.setitem(sys.modules, 'hart_intelligence', types.SimpleNamespace(app=hartos))
    secrets = {'security.secrets_manager': types.SimpleNamespace(get_secret=lambda name: '')}
    with swap_modules(secrets):
        assert adapter.install(host)
        yield host, hartos
    adapter.set_host_app(None)


def test_a_phones_agent_list_is_hartos_own_array_not_the_hosts_page(two_apps, phone):
    host, hartos = two_apps
    assert f'GET {aliases.MAILER} /getprompt_userid/ {aliases.SHORT_WAIT_S}' in \
        PeerLink._get_local_capabilities()['mobile_paths']
    reply = _ask(_device_link(phone), _api(phone, LIST_URL, method='GET'))
    assert reply[0]['status'] == 200, reply
    assert _body(reply[0]) == [{'prompt_id': '368', 'name': 'Rumi'}]   # an array the phone parses
    assert hartos.seen == [('device', PHONE_USER)]   # HARTOS's own gate decided: the device
    assert host.calls == []                          # Nunba's page never answered it


def test_another_users_token_is_refused_by_hartos_own_gate(two_apps, phone):
    host, hartos = two_apps
    url = f'https://{aliases.MAILER}/getprompt_userid/?user_id=99999'
    reply = _ask(_device_link(phone), _api(phone, url, method='GET'))
    assert reply[0]['status'] == 403, reply
    assert hartos.seen == [] and host.calls == []


def test_hartos_not_loaded_yet_is_not_here_never_the_hosts_page(two_apps, phone, monkeypatch):
    host, _ = two_apps
    monkeypatch.delitem(sys.modules, 'hart_intelligence', raising=False)
    monkeypatch.delitem(sys.modules, 'hart_intelligence_entry', raising=False)
    reply = _ask(_device_link(phone), _api(phone, LIST_URL, method='GET'))
    assert reply == [{'type': adapter.API_REPLY, 'not_here': True}]
    assert host.calls == []


def test_on_hartos_alone_the_row_runs_on_the_one_app_once(monkeypatch, phone):
    monkeypatch.setenv('NUNBA_BUNDLED', '1')
    monkeypatch.setenv('HEVOLVE_NODE_TIER', 'flat')
    for name in ('HEVOLVE_API_KEY', 'TRUSTED_PROXY', 'NUNBA_CI'):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(aliases, 'ALIASES', (HARTOS_ROW,))
    hartos = _hartos_app()
    monkeypatch.setitem(sys.modules, 'hart_intelligence', types.SimpleNamespace(app=hartos))
    secrets = {'security.secrets_manager': types.SimpleNamespace(get_secret=lambda name: '')}
    with swap_modules(secrets):
        assert adapter.install(hartos)          # standalone HARTOS: the host app IS HARTOS's
        reply = _ask(_device_link(phone), _api(phone, LIST_URL, method='GET'))
    assert reply[0]['status'] == 200 and _body(reply[0]) == [{'prompt_id': '368', 'name': 'Rumi'}]
    assert hartos.seen == [('device', PHONE_USER)]   # one hop, one gate


def test_only_the_agent_list_row_runs_on_hartos_own_app():
    hartos_rows = [(r.method, r.host, r.path) for r in aliases.ALIASES if r.app == aliases.HARTOS]
    assert hartos_rows == [('GET', aliases.MAILER, '/getprompt_userid/')]


def test_the_persona_list_goes_to_the_desktops_own_list():
    """Live 2026-12-06 (#169): a persona made on the linked tablet stored its photo on the desktop
    (the upload_image row) and never appeared on the Persona screen, which read central's list
    (Android VirtualTeacherApi: GET azurekong /db/get_all_images/{user_id}).  That call goes to
    Nunba's own /get_all_images/<user_id> (central's avatars, then this node's), on the host app
    where the avatars live, not HARTOS's."""
    url = f'https://{aliases.CLOUD}/db/get_all_images/4242'
    assert aliases.resolve('GET', url) == '/get_all_images/4242'
    row, _route = aliases.match('GET', url)
    assert row.app != aliases.HARTOS
    assert aliases.resolve('POST', url) is None


def test_the_voice_step_upload_goes_where_the_photo_went():
    """#169 (live 2026-12-06): the create screens' photo went to the desktop (the upload_image row)
    and their voice step's recording to central (Android Audio_upload_api: POST multipart audio,
    user_id, request_id to https://azurekong.hertzai.com/makeit/upload_audio/), where no avatar of
    that upload exists, so a tablet-made agent or persona never spoke with its recording.  Nunba's
    /upload/audio is MakeItTalk's canonical equivalent (routes/upload_routes.py: "replaces
    MakeItTalk /upload_audio"), and links the recording to the avatar of the same request_id."""
    url = f'https://{aliases.CLOUD}/makeit/upload_audio/'
    assert aliases.resolve('POST', url) == '/upload/audio'
    row, _route = aliases.match('POST', url)
    assert row.app != aliases.HARTOS
    assert aliases.resolve('GET', url) is None


def test_a_spoken_sentence_reaches_the_phone_over_the_device_link(phone, monkeypatch):  # noqa: F811
    """#282, measured 13 Dec 18:01:01 on the S23 off Wi-Fi with the relay link up: every
    sentence's voice event named /tts/audio/<file>, the phone fetched it from the desktop's
    LAN address and timed out after 8 s, so the agent was silent over the internet.  Nunba
    serves the file (routes/chatbot_routes.py /tts/audio/<filename>); one row lets the phone
    ask for it over the device link the way it asks for a portrait (the /uploads/ row)."""
    monkeypatch.setenv('NUNBA_BUNDLED', '1')
    monkeypatch.setenv('HEVOLVE_NODE_TIER', 'flat')
    for name in ('HEVOLVE_API_KEY', 'TRUSTED_PROXY', 'NUNBA_CI'):
        monkeypatch.delenv(name, raising=False)
    name = 'tts_0a477fc99ce2bde0.wav'                     # the 13 Dec reply's first sentence
    sentence = aliases.cloud_url_for(f'/tts/audio/{name}')
    assert sentence == f'https://{CLOUD}/tts/audio/{name}'
    assert aliases.resolve('GET', sentence + '?s=0') == f'/tts/audio/{name}?s=0'
    app = Flask('nunba')
    wav = b'RIFF' + bytes(range(40)) + b'WAVEfmt '

    def tts_serve_audio(filename):
        return (wav, 200, {'Content-Type': 'audio/wav'}) if filename == name else ('', 404)
    app.add_url_rule('/tts/audio/<filename>', 'tts_serve_audio', tts_serve_audio, methods=['GET'])
    _apply_api_auth(app)
    secrets = {'security.secrets_manager': types.SimpleNamespace(get_secret=lambda name: '')}
    with swap_modules(secrets):
        assert adapter.install(app)
        assert f'GET {CLOUD} /tts/audio/ 15' in PeerLink._get_local_capabilities()['mobile_paths']
        link = _device_link(phone)
        voice = _ask(link, {'type': 'api_request', 'method': 'GET', 'url': sentence + '?s=0',
                            'device_token': phone.token(), 'headers': {}, 'body_b64': ''})
    assert voice[0]['status'] == 200, voice
    assert base64.b64decode(voice[0]['body_b64']) == wav
