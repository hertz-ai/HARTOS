"""The phone's cloud calls this desktop answers, each mapped to the desktop's
own route.

A row is one call the phone already makes to the cloud -- method, cloud host,
cloud path (a prefix when it ends in '/') -- and the desktop route that does
the same job.  No row means the desktop does not answer that call, and the
phone sends it to the cloud unchanged.  scripts/gen_mobile_contract.py lists
every call the phone makes (integrations/mobile_adapter/contract.json); a row
is added only where the desktop has the canonical equivalent, with a test
that pins the reply the phone already reads.
"""
from typing import NamedTuple, Optional, Tuple
from urllib.parse import unquote, urlsplit


#: How long a phone waits for this desktop's answer to a call before it sends
#: the call to the cloud.  A short call is answered in well under this; a chat
#: turn runs an agent on the desktop's model (a local 4B's first teaching turn
#: measured ~45 s; a multi-step agent turn on the Mac desktop measured 7 min
#: on 2026-12-09), so 150 s sent most real turns to the cloud a second time.
#: A phone caps this with its own limit (Android main: 5 min on the device
#: link; the LAN client in Hevolve_React_Native #191: 30 min).
SHORT_WAIT_S = 15
CHAT_WAIT_S = 1200

#: The cloud host the phone's own calls go to (Android BuildConfig base_url /
#: chatbot_url, PeerLinkDiscovery.CLOUD_BACKEND_URL).
CLOUD = 'azurekong.hertzai.com'
#: The host of the phone's agent-list call (Android GridViewFragment.getCustomChats:
#: "https://mailer.hertzai.com/", "not in azurekong yet").
MAILER = 'mailer.hertzai.com'


#: Which app answers a row's desktop route.  HOST: the app the adapter is installed on (Nunba's
#: on a desktop, HARTOS's own when HARTOS runs alone).  HARTOS: HARTOS's own app, for a route
#: whose contract is HARTOS's where the host app serves the same path with another one (Nunba's
#: /prompts is its page view answering an object; HARTOS's is the array a phone parses; rv_5552
#: F1, 12-02).  The two are one app when HARTOS runs alone.
HOST = 'host'
HARTOS = 'hartos'


class Alias(NamedTuple):
    method: str      # GET, POST, ...
    host: str        # the cloud host the phone calls, e.g. azurekong.hertzai.com
    path: str        # the cloud path; a prefix when it ends with '/'
    desktop: str     # the desktop route; for a prefix, the rest of the path follows it
    wait_s: int = SHORT_WAIT_S   # how long the phone waits for this desktop
    app: str = HOST  # which app answers the route (HOST or HARTOS)


#: The rows (plan #185 phase 6 adds them one call at a time).
ALIASES: tuple = (
    # The Teach Yourself and custom-bot turns (Android TeachYourselfChatApi
    # and CustomChatBotAPI on the user Retrofit).  The desktop answers
    # central's contract for both with the turn /chat runs (Nunba
    # routes/chatbot_routes.py teachme2 / custom_gpt); a turn it does not
    # serve (kids transport scopes: 501) goes to the cloud.
    Alias('POST', CLOUD, '/chat/teachme2', '/chat/teachme2', CHAT_WAIT_S),
    Alias('POST', CLOUD, '/chat/custom_gpt', '/chat/custom_gpt', CHAT_WAIT_S),
    # The answer to an agent's ask (Android PersonAsk.send, desktop-only;
    # integrations.agent_engine.person_ask): the desktop holds its own asks,
    # and its one door takes the phone as the owner who allowed it
    # (social.auth.allowed_device_owner).  A phone's token names nobody on
    # the door's payment, draft and game-sound branches
    # (commerce.approvals.approver_from_request).
    Alias('POST', CLOUD, '/api/agent/approval', '/api/agent/approval'),
    # The read of one ask (GET ?ask_id=) the phone makes when the ask's
    # Firebase banner opened the app (Android PersonAsk.read, desktop-only,
    # as its answer goes): the card for the ask's own person, else 404 gone
    # (person_ask.read_from_request).
    Alias('GET', CLOUD, '/api/agent/approval', '/api/agent/approval'),
    # The phone's camera frames (Android DesktopCameraFrames, desktop-only,
    # one frame in 2 s): the desktop keeps each in its own frame store for
    # captions (Nunba routes/chatbot_routes.py vision_frame_ingest: JPEG
    # body, user_id and channel in the query, 204).  The cloud has no such
    # route, so a frame this desktop does not take goes to the phone's vision
    # WebSocket instead.  A frame is stale in seconds: the phone waits 5.
    Alias('POST', CLOUD, '/api/vision/frame', '/api/vision/frame', 5),
    # An agent's photo (Android Image_Upload_Api, the create flow's photo step: multipart
    # image, user_id, vtoonify, request_id, name to central's MakeItTalk).  Central answered
    # "being generated" and recorded no avatar for the owner's account since Jan 2025 (live
    # 2026-12-01, Rumi), so a phone-made agent spoke with the default face.  The desktop's
    # /upload/image is its canonical equivalent (Nunba routes/upload_routes.py): it records
    # the avatar here as the phone's user and replies with the "response" the phone reads and
    # the teacher_avatar_id the agent speaks as.
    Alias('POST', CLOUD, '/makeit/upload_image/', '/upload/image'),
    # The same create screens' voice step (Android Audio_upload_api: multipart audio, user_id,
    # request_id to central's MakeItTalk).  Its recording went to central while the photo above
    # came here, so the avatar of that upload never spoke with it (#169).  The desktop's
    # /upload/audio records it here and links it to the avatar of the same request_id, as a WAV.
    Alias('POST', CLOUD, '/makeit/upload_audio/', '/upload/audio'),
    # The Persona screen's list (Android VirtualTeacherApi: GET azurekong /db/get_all_images/{id},
    # through RetrofitManager's route client).  The avatars the phone makes go to this desktop (the
    # row above) and central never lists them: live 2026-12-06 a persona made on the Pad never
    # appeared (#169).  Nunba's /get_all_images lists central's avatars, then this node's.
    Alias('GET', CLOUD, '/db/get_all_images/', '/get_all_images/'),
    # The answer to a consent ask this desktop filed (Android
    # ConsentOverlayService / ConsentAnswer: POST /api/social/consent with
    # the ask's request_id, /consent/decline for a no), and the read of that
    # one ask the phone makes before it shows a credential card (GET
    # /api/social/consent?request_id=).  The desktop holds its own asks, so
    # a password typed on the phone goes to the desktop that asked over the
    # device link and never to the cloud (owner 2026-11-22: only to the node
    # that asked).  The phone marks these calls desktop-only when the ask
    # names this desktop (the ask's node_id is the key the handshake gave
    # it); the route itself refuses an answer that names another node or
    # another scope (consent_api._answered_ask).
    Alias('POST', CLOUD, '/api/social/consent', '/api/social/consent'),
    Alias('POST', CLOUD, '/api/social/consent/decline', '/api/social/consent/decline'),
    Alias('GET', CLOUD, '/api/social/consent', '/api/social/consent'),
    # The person's agent list (Android GridViewFragment.getCustomChats, GetPromptListApi:
    # GET https://mailer.hertzai.com/getprompt_userid/?user_id=).  Owner 12-02: "when linked
    # hybrid just like desktop, when not linked only central".  Linked, the phone gets HARTOS's
    # get_prompts array (her agents here merged with her cloud-side ones, ids its Integer reads;
    # not the page's own LOCAL/CLOUD entries), each face agent with its own portrait;
    # central records no avatar made here (above), so a list
    # read from central showed the stock face on every agent.  Not linked, the call goes to
    # central unchanged.  HARTOS's own app answers it: on a Nunba desktop the host's /prompts
    # is Nunba's page view (an object), and HARTOS's get_prompts is the array the phone parses,
    # with its device branch (central-range ids, portraits, the hybrid merge).
    Alias('GET', MAILER, '/getprompt_userid/', '/prompts', SHORT_WAIT_S, HARTOS),
    # A file this desktop serves (Nunba routes/upload_routes.py /uploads/<path>): an agent's
    # portrait in that list, loaded by the phone's image loader through this link, so it reaches
    # the phone on the LAN, on the relay and with no internet (owner 12-02).  The URL the phone
    # gets is this row's cloud URL (cloud_url_for); with no desktop linked it goes to central.
    Alias('GET', CLOUD, '/uploads/', '/uploads/'),
    # A spoken sentence this desktop made (Nunba routes/chatbot_routes.py /tts/audio/<filename>):
    # the voice event names /tts/audio/<file>, and off the home network the phone cannot reach
    # the desktop's LAN address.  Measured 13 Dec 18:01:01 on the S23 with the relay link up:
    # every sentence timed out after 8 s, so the agent was silent over the internet (#282).
    # The phone asks for it over the device link as for a portrait; a sentence WAV is far
    # under the adapter's 4 MB.
    Alias('GET', CLOUD, '/tts/audio/', '/tts/audio/'),
)


def cloud_url_for(desktop_path: str, method: str = 'GET', aliases: Optional[tuple] = None) -> Optional[str]:
    """The cloud URL whose call a row resolves to ``desktop_path``: what this desktop hands a
    phone for a path it serves, so the phone's call goes to whichever desktop its link reaches
    (LAN, relay) and to the cloud when none.  The reverse of resolve(); None when no row covers
    the path (a caller then hands out nothing it cannot reach)."""
    if not desktop_path or not desktop_path.startswith('/') or not _safe(desktop_path):
        return None
    for row in (ALIASES if aliases is None else aliases):
        if row.method != (method or '').upper():
            continue
        if row.desktop.endswith('/') and desktop_path.startswith(row.desktop):
            return f'https://{row.host}{row.path}{desktop_path[len(row.desktop):]}'
        if desktop_path == row.desktop:
            return f'https://{row.host}{row.path}'
    return None


def _safe(path: str) -> bool:
    """A path whose segments are plain: no '..' or empty segment to walk out
    of the prefix it matched.  Judged as the desktop routes it, decoded
    ('%2e%2e' is '..' to the route), with a backslash read as a separator."""
    path = unquote(path).replace('\\', '/')
    return all(seg not in ('..', '.') for seg in path.split('/')[1:]) and '//' not in path


def match(method: str, url: str, aliases: Optional[tuple] = None) -> Optional[Tuple[Alias, str]]:
    """The row that answers this cloud call and its desktop route (with the
    call's query), or None when no row covers it."""
    parts = urlsplit(url or '')
    if not parts.hostname or not _safe(parts.path or '/'):
        return None
    method = (method or '').upper()
    for row in (ALIASES if aliases is None else aliases):
        if row.method != method or row.host != parts.hostname:
            continue
        if row.path.endswith('/') and parts.path.startswith(row.path):
            target = row.desktop + parts.path[len(row.path):]
        elif parts.path == row.path:
            target = row.desktop
        else:
            continue
        return row, target + ('?' + parts.query if parts.query else '')
    return None


def resolve(method: str, url: str, aliases: Optional[tuple] = None) -> Optional[str]:
    """The desktop route (with the call's query) that answers this cloud
    call, or None when no row covers it (match's route)."""
    found = match(method, url, aliases)
    return found[1] if found else None


def _serves(app, row) -> bool:
    """Whether ``app`` serves ``row``'s desktop route for its method (a prefix
    row: a route under its prefix)."""
    if row.desktop.endswith('/'):
        return any(rule.rule.startswith(row.desktop) and row.method in (rule.methods or ())
                   for rule in app.url_map.iter_rules())
    try:
        app.url_map.bind('localhost').match(row.desktop, method=row.method)
        return True
    except Exception:
        return False


def on_host(app, aliases: Optional[tuple] = None, hartos_app=None) -> tuple:
    """The rows whose desktop route the app answering them serves for the
    row's method: a route this desktop lacks is never claimed (a phone would
    only meet a 404 there before going to the cloud).  A HOST row is judged on
    ``app``; a HARTOS row on ``hartos_app``, and kept while HARTOS's app is not
    loaded yet (the adapter answers it not_here until it is)."""
    rows = ALIASES if aliases is None else aliases
    kept = []
    for row in rows:
        if row.app == HARTOS:
            ok = hartos_app is None or _serves(hartos_app, row)
        else:
            ok = _serves(app, row)
        if ok:
            kept.append(row)
    return tuple(kept)


def served(aliases: Optional[tuple] = None) -> list:
    """What the handshake tells a phone this desktop answers: one
    "METHOD host path wait_s" per row (a path ending in '/' is a prefix;
    wait_s is how long the phone waits for this desktop before the cloud)."""
    return [f'{a.method} {a.host} {a.path} {a.wait_s}'
            for a in (ALIASES if aliases is None else aliases)]
