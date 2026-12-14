"""The mobile adapter: a phone's cloud API call, answered by this desktop.

Owner 10-06: every phone API reaches the person's own desktop over the
PeerLink device link (the LAN, else the relay), and one adapter fronts them
all.  It maps the cloud path the phone already calls to the desktop's own
canonical route (aliases.py) and runs that route, so nothing is implemented a
second time.  The phone sends the call as an ``api_request`` on 'dispatch';
a call this desktop does not answer gets ``not_here`` at once, and the phone
sends it to the cloud unchanged.

The route runs in-process on the app its row names (aliases.Alias.app: the
host app, or HARTOS's own app for a route whose contract is HARTOS's), through
the same API gate a phone's HTTP call passes (security.middleware: the device bearer, the
owner's device_access grant, a JSON body's user_id equal to the token's), as
a remote caller -- never as this machine -- so the gate applies exactly the
rules it applies to that phone over HTTP.
"""
import base64
import binascii
import json
import logging
import uuid
from typing import Any, Optional

from . import aliases

logger = logging.getLogger('hevolve.mobile_adapter')

#: The frame a phone's answer comes back in.
API_REPLY = 'api_reply'

#: The largest request or reply body one call carries over the link.  Past it
#: the phone keeps the call on the cloud, so a large upload never holds the
#: link a chat turn needs (the relay's own frame cap is 8 MB).
MAX_BODY_BYTES = 4 * 1024 * 1024

#: The request headers carried into the desktop route, besides the bearer.
_CARRIED_HEADERS = ('Content-Type', 'Accept', 'Accept-Language')

#: The caller address the gate sees for an adapted call, followed by the
#: device's peer id: not loopback, so the gate never takes a phone for this
#: machine; not an address a LAN host could also have; and one per device, so
#: a limiter keyed by the caller's address (core.auth_local.client_key)
#: charges each phone its own budget, as each phone's own address did over
#: HTTP.
REMOTE_ADDR = 'peerlink-device'

#: The WSGI environ key under which an adapted call names the device link it
#: came over (carried_link).  Its own key, so a reader never parses the caller
#: address: core.auth_local is that address's one reader, and it folds case.
LINK_ENVIRON = 'hartos.device_link'

_NOT_HERE = {'type': API_REPLY, 'not_here': True}

_HOST_APP = None
#: The rows this desktop claims: aliases.ALIASES whose route the app each row names serves
#: (aliases.on_host).
_ROWS: tuple = ()


def _hartos_app():
    """HARTOS's own app (hart_intelligence_entry's), read without importing it
    (core.safe_hartos_attr), or None while it is not loaded yet.  It is the
    host app when HARTOS runs alone."""
    from core.safe_hartos_attr import safe_hartos_attr
    return safe_hartos_attr('app')


def set_host_app(app) -> None:
    """The Flask app whose routes answer adapted calls: the app bootstrap
    serves (Nunba's on a desktop, hart_intelligence_entry's standalone), and
    the rows of it this desktop claims (a HARTOS row judged on HARTOS's own
    app, aliases.on_host)."""
    global _HOST_APP, _ROWS
    _HOST_APP = app
    _ROWS = aliases.on_host(app, hartos_app=_hartos_app()) if app is not None else ()


def _token_user(token: str) -> str:
    """The user a device token names (read, not verified: the gate verifies)."""
    try:
        import jwt as pyjwt
        claims = pyjwt.decode(token, options={'verify_signature': False,
                                              'verify_exp': False},
                              algorithms=['HS256'])
    except Exception:
        return ''
    return str(claims.get('user_id') or '')


def _request_id(body: bytes) -> str:
    """The id the call names in its JSON body, else a fresh one.  A request
    with no id is background to this desktop (core.foreground.mark_view via
    dispatch.is_genuine_user_request), and a phone's call is the person
    acting now: the phone's teach and custom-bot bodies carry none (their
    routes mint one inside the view, after the foreground rule ran)."""
    try:
        rid = json.loads(body).get('request_id') if body else None
    except (ValueError, AttributeError, UnicodeDecodeError):
        rid = None
    return str(rid) if rid else f'device-{uuid.uuid4().hex[:12]}'


def adapted_environ(peer_id: str) -> dict:
    """The environ an adapted call from device link ``peer_id`` runs with:
    its caller address (REMOTE_ADDR) and the link it came over
    (LINK_ENVIRON)."""
    return {'REMOTE_ADDR': f'{REMOTE_ADDR}/{peer_id}', LINK_ENVIRON: peer_id}


def carried_link(environ) -> Optional[str]:
    """The peer id of the device link this adapter carried the request over,
    or None for any other request."""
    peer = environ.get(LINK_ENVIRON)
    return peer if isinstance(peer, str) and peer else None


def _reply(status: int, body: bytes, content_type: str = 'application/json') -> dict:
    return {'type': API_REPLY, 'status': status, 'content_type': content_type,
            'body_b64': base64.b64encode(body).decode('ascii')}


def answer(link, frame: dict) -> dict:
    """Run one adapted call for a device link and return its reply frame."""
    method = str(frame.get('method') or 'GET').upper()
    url = str(frame.get('url') or '')
    found = aliases.match(method, url, _ROWS)
    if found is None or _HOST_APP is None:
        return _NOT_HERE
    row, route = found
    # The app the row names answers it, through that app's own gate: a HARTOS row on
    # HARTOS's own app, never the host's same path with another contract (rv_5552 F1).
    target_app = _hartos_app() if row.app == aliases.HARTOS else _HOST_APP
    if target_app is None:
        logger.info("Device %s %s %s: HARTOS is not loaded yet; the phone asks the cloud",
                    link.peer_id, method, url.split('?', 1)[0])
        return _NOT_HERE
    token = frame.get('device_token')
    token = token if isinstance(token, str) else ''
    if token and _token_user(token) != link.user_id:
        logger.warning("Device %s sent a call under another user's token; refused",
                       link.peer_id)
        return _reply(403, b'{"error":"the token is not this link\'s user"}')
    try:
        body = base64.b64decode(frame.get('body_b64') or '', validate=True)
    except (binascii.Error, ValueError):
        return _reply(400, b'{"error":"body is not base64"}')
    if len(body) > MAX_BODY_BYTES:
        return _NOT_HERE
    sent = frame.get('headers') if isinstance(frame.get('headers'), dict) else {}
    headers = {h: str(sent[h]) for h in _CARRIED_HEADERS if h in sent}
    if token:
        headers['Authorization'] = f'Bearer {token}'
    headers['X-HARTOS-Request-ID'] = _request_id(body)
    with target_app.test_client() as client:
        resp = client.open(route, method=method, data=body or None, headers=headers,
                           environ_base=adapted_environ(link.peer_id))
    data = resp.get_data()
    if len(data) > MAX_BODY_BYTES:
        return _NOT_HERE
    # Shape only, never the body.
    logger.info("Device %s %s %s -> %s %d (%d bytes)", link.peer_id, method,
                url.split('?', 1)[0], route.split('?', 1)[0], resp.status_code, len(data))
    return _reply(resp.status_code, data, resp.headers.get('Content-Type', ''))


def handle_api_request(channel: str, data: Any, peer_id: str) -> Optional[dict]:
    """The 'dispatch' handler for a device's ``api_request``: anything else
    is not this handler's (None, other handlers decide)."""
    from core.peer_link.channels import API_REQUEST
    if not isinstance(data, dict) or data.get('type') != API_REQUEST:
        return None
    try:
        from core.peer_link.link_manager import get_link_manager
        link = get_link_manager().get_device_link(peer_id)
    except Exception as e:
        logger.warning("Device API call from %s unanswered: link lookup failed: %s",
                       peer_id, e)
        return None
    if link is None:
        return None
    try:
        return answer(link, data)
    except Exception as e:
        logger.warning("Device %s API call failed on the desktop: %s", peer_id, e)
        return _reply(502, b'{"error":"the desktop could not run this call"}')


def install(app) -> bool:
    """Answer a person's own devices' API calls on the device link: the host
    app, the one 'dispatch' handler (bound once however often this runs), and
    the paths the handshake names -- the rows whose route the app each row
    names serves (``app``, or HARTOS's own app for a HARTOS row; aliases.on_host),
    so call it after the routes are registered.  False when PeerLink is not
    available."""
    try:
        from core.peer_link.channels import API_REQUEST
        from core.peer_link.link_manager import get_link_manager
    except Exception as e:
        logger.warning("Mobile adapter not installed: %s", e)
        return False
    set_host_app(app)
    manager = get_link_manager()
    manager.register_channel_handler('dispatch', handle_api_request,
                                     answers=(API_REQUEST,))
    manager.advertise('mobile_paths', aliases.served(_ROWS))
    return True
