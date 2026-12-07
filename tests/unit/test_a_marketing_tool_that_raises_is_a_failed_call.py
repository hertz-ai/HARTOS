"""A marketing tool whose call raises is a failed call, answered once (D2).

THE OWNER (decision D2, 2026-12-01): a failed tool call raises once and is
caught once.  For an autogen tool that one catch is hartos.helper.
executor_refusal, installed for every seat by force_apply_autogen_json_fix
from on_autogen_import: the model reads core.tool_logging.refusal_for's text,
masked by the credential vault, and one record is written for the call
(core.tool_logging.log_refused_call).

WHAT WAS WRONG (HEAD e3ebac097; #370, the D2 follow-ups)
  post_to_channel, create_campaign and verify_facts
  (integrations/agent_engine/marketing_tools.py, registered only as autogen
  tools by register_marketing_tools, which create_recipe and reuse_recipe
  call) each caught every exception themselves and RETURNED
  {"success": false, "error": str(e), ...}:
    * core.constants.tool_reply_failed reads that JSON as work done, so
      CREATE's banker banks the failed step and REUSE's gate credits it;
    * the error text reached the model unmasked (a channel's API error can
      carry its token);
    * no failure record was written.
  verify_facts' reply was meant to fail closed ("an error here must NOT read
  as 'nothing was wrong with the claims'"); to the pipeline's readers it
  read as work done.  publish_to_instagram_feed (through
  _publish_instagram_feed), create_referral_campaign, get_growth_metrics,
  record_demo_video and post_to_channel_via_browser had the same catch, the
  last two answering {"ok": false, "error": str(e)}.

THE RULE these pin: the exception reaches the executor's one catch.  The
model reads "Error: the <tool> call could not be done: it raised <type>:
<masked message>", tool_reply_failed reads it as failed, and exactly one
"TOOL EXECUTION ERROR: <tool>" record is written.

ITEM 12 (the second half of the file): an answer the tool gives itself that
says the call could not be done (no consent, no such channel, the channel
refused the post, no video made, ...) is a core.tool_refusal.ToolRefused it
raises with fields= its whole reply: the model reads that JSON plus status
'refused', the code, the retry mode and the note, tool_reply_failed reads
it as failed, and one "[TOOL-CALL-REFUSED] <tool>" record is written.  A
pending post, the owner's own answer (declined, turned the channel off),
grounded and rejected claims and every success are not touched:
test_marketing_consent_and_links.py, test_grounded_facts_goal.py and
test_every_campaign_caller_creates_the_campaign.py pin them.

Boundaries mocked: the consent store, the admin channel config, the
platform behind a connected channel (an adapter whose send or publish
raises or refuses), the database session, the screen and the disk under the
demo recorder, the browser loop, the Liquid UI card push, and the
credential vault (it masks SECRET).  The tools, the channel integration and
registry, the recorder, the browser poster, the executor and the renderer
are the real ones; the item-12 channel cases run on
test_marketing_consent_and_links.py's `world` (real consent, binding and
person_ask stores).

    python -m pytest tests/unit/test_a_marketing_tool_that_raises_is_a_failed_call.py -q
"""
import asyncio
import json
import os
import sys
import threading
import time
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..'))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import core.tool_logging as tl  # noqa: E402
from core.constants import tool_reply_failed  # noqa: E402
from integrations.channels.base import (  # noqa: E402
    ChannelAdapter, ChannelConfig, ChannelStatus, SendResult)
# The one catch's fixtures (the patched executor, the agent_logger records)
# and the vault stand-in, shared with D2's own test file.
from tests.unit.test_a_tool_failure_is_raised_and_caught_once import (  # noqa: E402,F401
    ALIAS, SECRET, _executed, _Vault, executor, tool_log)


class _Registrar:
    """Stands in for the autogen helper/assistant pair: keeps each closure
    register_marketing_tools hands to register_for_execution."""

    def __init__(self):
        self.funcs = {}

    def register_for_llm(self, name=None, description=None):
        return lambda f: f

    def register_for_execution(self, name=None):
        def keep(f):
            self.funcs[name] = f
            return f
        return keep


def _marketing_funcs(user_id='system_bootstrap'):
    from integrations.agent_engine.marketing_tools import register_marketing_tools
    reg = _Registrar()
    register_marketing_tools(reg, reg, user_id)
    return reg.funcs


def _one_error_record(records, tool):
    """The one record of ``tool``'s failed call: no other record names the
    call (refused, error or success)."""
    heads = (f'[TOOL-CALL-REFUSED] {tool}:', f'TOOL EXECUTION ERROR: {tool} - ',
             f'TOOL EXECUTION SUCCESS: {tool} ')
    got = [r for r in records if r.startswith(heads)]
    assert len(got) == 1, records
    assert got[0].startswith(f'TOOL EXECUTION ERROR: {tool} - '), got
    return got[0]


def _consent_granted(monkeypatch):
    """The operator's standing public_exposure consent, granted (the consent
    store _external_post_allowed reads)."""
    from integrations.social import consent_service, models

    @contextmanager
    def _no_db(*a, **k):
        yield Mock()
    monkeypatch.setattr(models, 'db_session', _no_db)
    monkeypatch.setattr(consent_service.ConsentService, 'check_consent',
                        staticmethod(lambda *a, **k: True))


# ---------------------------------------------------------------------------
# post_to_channel: the platform behind a connected channel raises on send.
# ---------------------------------------------------------------------------
_CHAT = '-1001234567'     # a Telegram group: needs no subscription record


class _Connected(ChannelAdapter):
    """A connected channel standing in for its platform (``channel``)."""

    channel = 'telegram'

    def __init__(self):
        super().__init__(ChannelConfig())
        self.status = ChannelStatus.CONNECTED
        self._running = True
        self.sent = []

    @property
    def name(self):
        return self.channel

    async def connect(self):
        return True

    async def disconnect(self):
        return None

    async def send_message(self, chat_id, text, reply_to=None, media=None,
                           buttons=None):
        self.sent.append((chat_id, text))
        return SendResult(success=True, message_id='m-1')

    async def edit_message(self, chat_id, message_id, text, buttons=None):
        return SendResult(success=True, message_id=message_id)

    async def delete_message(self, chat_id, message_id):
        return True

    async def send_typing(self, chat_id):
        return None

    async def get_chat_info(self, chat_id):
        return None


class _RaisingTelegram(_Connected):
    """A connected Telegram channel whose platform answers the send with an
    error that names the bot token, as a Telegram API URL does."""

    async def send_message(self, chat_id, text, reply_to=None, media=None,
                           buttons=None):
        self.sent.append((chat_id, text))
        raise RuntimeError(f'Telegram answered 502 for https://api.telegram.org/'
                           f'bot{SECRET}/sendMessage')


def _channel_node(monkeypatch, adapter, channels):
    """A node where ``adapter``'s channel is connected: the operator's
    public_exposure consent granted, the admin config holding ``channels``,
    and the real channel integration over a running loop holding the
    adapter.  A generator: the fixtures yield from it."""
    from integrations.channels import flask_integration
    from integrations.channels.admin import api as admin_api
    from integrations.channels.registry import ChannelRegistry

    _consent_granted(monkeypatch)
    monkeypatch.setattr(admin_api, 'get_api',
                        lambda: SimpleNamespace(_channels=channels))
    loop = asyncio.new_event_loop()
    thread = threading.Thread(target=loop.run_forever, daemon=True,
                              name='test-channel-loop')
    thread.start()
    deadline = time.monotonic() + 5
    while not loop.is_running() and time.monotonic() < deadline:
        time.sleep(0.01)
    assert loop.is_running(), 'the channel loop did not start'
    registry = ChannelRegistry()
    registry.register(adapter)
    integration = flask_integration.FlaskChannelIntegration.__new__(
        flask_integration.FlaskChannelIntegration)
    integration.registry = registry
    integration._loop = loop
    integration._thread = None
    monkeypatch.setattr(flask_integration, '_integration', integration)
    yield adapter
    loop.call_soon_threadsafe(loop.stop)
    thread.join(timeout=5)
    loop.close()


@pytest.fixture()
def connected_telegram(monkeypatch):
    """Telegram connected, its posts going to one group, its platform
    raising on send."""
    yield from _channel_node(monkeypatch, _RaisingTelegram(), {
        'telegram': {'channel_type': 'telegram', 'enabled': True,
                     'announce_chat_id': _CHAT}})


def test_a_post_whose_platform_raises_is_one_failed_call(
        executor, tool_log, monkeypatch, connected_telegram):
    monkeypatch.setattr(tl, 'credential_vault', lambda: _Vault())
    reply = _executed(executor, {'post_to_channel': _marketing_funcs()['post_to_channel']},
                      'post_to_channel',
                      json.dumps({'channel': 'telegram',
                                  'content': 'Speech practice for kids, free.'}))
    # The post reached the platform once: the catch below is the send's.
    assert connected_telegram.sent == [(_CHAT, 'Speech practice for kids, free.')]
    assert reply.startswith(
        'Error: the post_to_channel call could not be done: it raised '
        'RuntimeError: Telegram answered 502 for '
        f'https://api.telegram.org/bot{ALIAS}/sendMessage.'), reply
    assert SECRET not in reply, reply
    assert tool_reply_failed(reply), reply
    record = _one_error_record(tool_log, 'post_to_channel')
    assert 'Traceback' in record and SECRET not in record, record


# ---------------------------------------------------------------------------
# create_campaign: the database raises while the campaign is written.
# ---------------------------------------------------------------------------
def _locked(statement):
    """The error SQLAlchemy raises for ``statement`` on a locked SQLite file."""
    import sqlite3
    from sqlalchemy.exc import OperationalError
    return OperationalError(statement, {},
                            sqlite3.OperationalError('database is locked'))


class _LockedSession:
    """A database session on a locked SQLite file: every read and write
    fails as one does."""

    def __init__(self):
        self.added, self.committed, self.closed = [], False, False

    def query(self, *entities):
        raise _locked('SELECT')

    def add(self, row):
        self.added.append(row)

    def flush(self):
        raise _locked('INSERT INTO campaigns')

    def commit(self):
        self.committed = True

    def close(self):
        self.closed = True


def test_a_campaign_the_database_cannot_write_is_one_failed_call(
        executor, tool_log, monkeypatch):
    import integrations.social.models as models
    session = _LockedSession()
    monkeypatch.setattr(models, 'get_db', lambda: session)
    reply = _executed(executor, {'create_campaign': _marketing_funcs('owner_7')['create_campaign']},
                      'create_campaign',
                      json.dumps({'name': 'McGroce shoppers',
                                  'description': 'Awareness for shoppers',
                                  'budget': 60}))
    assert reply.startswith(
        'Error: the create_campaign call could not be done: it raised '
        'OperationalError: (sqlite3.OperationalError) database is locked'), reply
    assert tool_reply_failed(reply), reply
    _one_error_record(tool_log, 'create_campaign')
    # The write was tried, nothing was committed, and the session closed.
    assert len(session.added) == 1 and not session.committed and session.closed


# ---------------------------------------------------------------------------
# verify_facts: claims it cannot read.  Every fetch failure is already a
# rejection with its reason (grounded_facts._fetch); what raised into the
# tool's own catch was a claims_json it could not read.
# ---------------------------------------------------------------------------
@pytest.mark.parametrize('claims_json,raised', [
    ('the octopus has nine brains', 'JSONDecodeError: Expecting value'),
    ('["The octopus has nine brains."]',
     "AttributeError: 'str' object has no attribute 'get'"),
])
def test_claims_the_tool_cannot_read_are_one_failed_call(
        executor, tool_log, monkeypatch, claims_json, raised):
    from integrations.agent_engine import grounded_facts

    def _no_fetch(*a, **k):
        raise AssertionError('no source may be fetched for claims never read')
    monkeypatch.setattr(grounded_facts, '_fetch', _no_fetch)
    reply = _executed(executor, {'verify_facts': _marketing_funcs()['verify_facts']},
                      'verify_facts', json.dumps({'claims_json': claims_json}))
    assert reply.startswith(
        f'Error: the verify_facts call could not be done: it raised {raised}'), reply
    # Still fail closed, and now read as failed by the banker and the gate.
    assert tool_reply_failed(reply), reply
    _one_error_record(tool_log, 'verify_facts')


# ---------------------------------------------------------------------------
# publish_to_instagram_feed: Meta throttles the publish.  The Instagram
# adapter raises ChannelRateLimitError for Graph API codes 4/17/32
# (InstagramAdapter._publish_error); every other platform error is its own
# SendResult(success=False) answer, which stays.
# ---------------------------------------------------------------------------
class _RateLimitedInstagram(_Connected):
    """A connected Instagram business account that Meta is throttling."""

    channel = 'instagram'

    def __init__(self):
        super().__init__()
        self.published = []

    async def publish_photo(self, image_url, caption=''):
        from integrations.channels.base import ChannelRateLimitError
        self.published.append(('photo', image_url))
        raise ChannelRateLimitError(3600)

    async def publish_reel(self, video_url, caption=''):
        from integrations.channels.base import ChannelRateLimitError
        self.published.append(('reel', video_url))
        raise ChannelRateLimitError(3600)


@pytest.fixture()
def rate_limited_instagram(monkeypatch):
    yield from _channel_node(monkeypatch, _RateLimitedInstagram(), {})


def test_a_feed_post_the_platform_throttles_is_one_failed_call(
        executor, tool_log, rate_limited_instagram):
    funcs = _marketing_funcs()
    reply = _executed(executor, {'publish_to_instagram_feed':
                                 funcs['publish_to_instagram_feed']},
                      'publish_to_instagram_feed',
                      json.dumps({'media_url': 'https://cdn.example/tips.jpg',
                                  'caption': 'Speech practice for kids, free.'}))
    assert rate_limited_instagram.published == [
        ('photo', 'https://cdn.example/tips.jpg')]
    assert reply.startswith(
        'Error: the publish_to_instagram_feed call could not be done: it '
        'raised ChannelRateLimitError: Rate limited. Retry after 3600s'), reply
    assert tool_reply_failed(reply), reply
    _one_error_record(tool_log, 'publish_to_instagram_feed')


# ---------------------------------------------------------------------------
# create_referral_campaign and get_growth_metrics: the database is locked.
# ---------------------------------------------------------------------------
@pytest.mark.parametrize('tool,arguments', [
    ('create_referral_campaign', {'name': 'Bring a friend',
                                  'description': 'Referral push',
                                  'budget': 40}),
    ('get_growth_metrics', {}),
])
def test_a_locked_database_is_one_failed_call(
        executor, tool_log, monkeypatch, tool, arguments):
    import integrations.social.models as models
    session = _LockedSession()
    monkeypatch.setattr(models, 'get_db', lambda: session)
    reply = _executed(executor, {tool: _marketing_funcs('owner_7')[tool]},
                      tool, json.dumps(arguments))
    assert reply.startswith(
        f'Error: the {tool} call could not be done: it raised '
        f'OperationalError: (sqlite3.OperationalError) database is locked'), reply
    assert tool_reply_failed(reply), reply
    _one_error_record(tool_log, tool)
    # Nothing was written or committed, and the session closed.
    assert session.added == [] and not session.committed and session.closed


# ---------------------------------------------------------------------------
# record_demo_video: the screen is captured and the disk is full.  The
# recorder's mp4 write fails, its GIF fallback fails too, and that raise
# leaves FrameCapture.record_to_video (its own {ok: False} answers, no
# imageio and no frames, are not touched).
# ---------------------------------------------------------------------------
def test_a_demo_the_disk_cannot_hold_is_one_failed_call(
        executor, tool_log, monkeypatch, tmp_path):
    import io
    import imageio.v2 as imageio
    from PIL import Image
    from integrations.remote_desktop import frame_capture
    shot = io.BytesIO()
    Image.new('RGB', (8, 8), 'white').save(shot, 'JPEG')
    monkeypatch.setattr(frame_capture.FrameCapture, 'capture_frame',
                        lambda self: shot.getvalue())
    monkeypatch.setattr('core.platform_paths.get_data_dir',
                        lambda: str(tmp_path))
    written = []

    def _full_disk(path, frames, **kw):
        written.append((os.path.splitext(path)[1], len(frames)))
        raise OSError(28, 'No space left on device', path)
    monkeypatch.setattr(imageio, 'mimwrite', _full_disk)
    reply = _executed(executor, {'record_demo_video':
                                 _marketing_funcs()['record_demo_video']},
                      'record_demo_video',
                      json.dumps({'duration_s': 2, 'fps': 5}))
    # Ten frames, written as mp4 and then as GIF; both failed.
    assert written == [('.mp4', 10), ('.gif', 10)], (written, reply)
    assert reply.startswith(
        'Error: the record_demo_video call could not be done: it raised '
        'OSError: [Errno 28] No space left on device'), reply
    assert ".gif'" in reply, reply
    assert tool_reply_failed(reply), reply
    _one_error_record(tool_log, 'record_demo_video')


# ---------------------------------------------------------------------------
# post_to_channel_via_browser: two platforms named in one call.  The
# poster's own answers (no intent for the platform, no web composer, the
# loop ending without publishing) are refusals, pinned in item 12 below; the
# browser loop raising is a raise like this one (item 12's loop-raises case).
# ---------------------------------------------------------------------------
def test_a_browser_post_naming_two_platforms_is_one_failed_call(
        executor, tool_log, monkeypatch):
    import types
    _consent_granted(monkeypatch)
    driven = []
    loop_mod = types.ModuleType('integrations.vlm.local_loop')
    loop_mod.run_local_agentic_loop = (
        lambda message, **kw: driven.append(message) or {'status': 'success'})
    monkeypatch.setitem(sys.modules, 'integrations.vlm.local_loop', loop_mod)
    reply = _executed(executor, {'post_to_channel_via_browser':
                                 _marketing_funcs()['post_to_channel_via_browser']},
                      'post_to_channel_via_browser',
                      json.dumps({'channel': ['twitter', 'linkedin'],
                                  'content': 'Speech practice for kids, free.'}))
    assert driven == []                      # no browser was driven
    assert reply.startswith(
        'Error: the post_to_channel_via_browser call could not be done: it '
        "raised AttributeError: 'list' object has no attribute 'lower'"), reply
    assert tool_reply_failed(reply), reply
    _one_error_record(tool_log, 'post_to_channel_via_browser')


# ===========================================================================
# Item 12 (#370): a failure answer a tool KEPT is a refusal it raises.
#
# The coordinator, 2026-12-05: under D2 an answer that says the call could
# not be done is not returned as {"success"/"ok": false, ...}, which
# tool_reply_failed reads as work done.  The tool raises
# core.tool_refusal.ToolRefused with fields= its whole reply (the dispatcher
# shape: refusal_fields merged where the answer is built, raise_if_refused
# where the tool hands it on).  The reply keeps every key it had and adds
# status 'refused', the refused code, the retry mode and the note.  A
# pending post (an ask is open, a connect is being watched) and the owner's
# own answer (declined, turned the channel off) are not refusals and stay
# as they are; test_marketing_consent_and_links.py pins those.
#
# Retry modes: what only the owner, the operator or the machine can fix is
# marketing_tools._retry_when_no_call_can_fix(): RETRY_NEVER on a person's
# turn, RETRY_FINISH_WITHOUT otherwise; a test runs in no person's turn.
# What the agent's own arguments fix is RETRY_AFTER_FIX; the browser loop
# ending without publishing may clear without anyone acting, RETRY_LATER.
# The loop raising is not a refusal: it is a raise the executor answers.
# ===========================================================================
from core.tool_refusal import (  # noqa: E402
    RETRY_AFTER_FIX, RETRY_FINISH_WITHOUT, RETRY_LATER)
from tests.unit.test_marketing_consent_and_links import (  # noqa: E402,F401
    OTHER, TOKEN, _Adapter, _destination, _Instagram, _owner_enters,
    _register_another_way, _watch_ends, world)

_NO_CALL_CAN_FIX = RETRY_FINISH_WITHOUT     # no person's turn in a test


def _one_refused_record(records, tool):
    """The one record of ``tool``'s refused call: a refusal WARNING, and no
    other record names the call."""
    heads = (f'[TOOL-CALL-REFUSED] {tool}:', f'TOOL EXECUTION ERROR: {tool} - ',
             f'TOOL EXECUTION SUCCESS: {tool} ')
    got = [r for r in records if r.startswith(heads)]
    assert len(got) == 1, records
    assert got[0].startswith(f'[TOOL-CALL-REFUSED] {tool}:'), got
    return got[0]


def _refusal(reply, tool, code, retry, records):
    """``tool``'s JSON refusal as the model reads it, checked: status
    'refused' with its code and retry mode, the note naming the tool, read
    as failed, and one refusal record.  Returns the reply's fields."""
    said = json.loads(reply)
    assert (said.get('status'), said.get('refused'), said.get('retry')) == (
        'refused', code, retry), reply
    assert said['note'].startswith(
        f'Error: the {tool} call could not be done: '), reply
    assert tool_reply_failed(reply), reply
    _one_refused_record(records, tool)
    return said


def _call(executor, tool, user_id='system_bootstrap', **arguments):
    """One model call of the marketing tool ``tool``, through the executor."""
    return _executed(executor, {tool: _marketing_funcs(user_id)[tool]}, tool,
                     json.dumps(arguments))


def _consent_denied(monkeypatch):
    from integrations.social import consent_service, models

    @contextmanager
    def _no_db(*a, **k):
        yield Mock()
    monkeypatch.setattr(models, 'db_session', _no_db)
    monkeypatch.setattr(consent_service.ConsentService, 'check_consent',
                        staticmethod(lambda *a, **k: False))


def _browser_loop(monkeypatch, answer):
    """The VLM browser loop (the boundary that drives the browser): records
    each task; ``answer`` is what it returns, or an exception it raises."""
    import types
    driven = []

    def run_local_agentic_loop(message, **kw):
        driven.append(message)
        if isinstance(answer, Exception):
            raise answer
        return answer
    loop_mod = types.ModuleType('integrations.vlm.local_loop')
    loop_mod.run_local_agentic_loop = run_local_agentic_loop
    monkeypatch.setitem(sys.modules, 'integrations.vlm.local_loop', loop_mod)
    return driven


# ── P1: no standing public_exposure consent (three tools) ───────────────
@pytest.mark.parametrize('tool,arguments', [
    ('post_to_channel', {'channel': 'telegram', 'content': 'hello'}),
    ('publish_to_instagram_feed', {'media_url': 'https://cdn.example/a.jpg'}),
    ('post_to_channel_via_browser', {'channel': 'twitter', 'content': 'hi'}),
])
def test_a_post_without_the_operators_consent_is_refused(
        executor, tool_log, monkeypatch, tool, arguments):
    _consent_denied(monkeypatch)
    said = _refusal(_call(executor, tool, **arguments), tool,
                    'consent_required', _NO_CALL_CAN_FIX, tool_log)
    assert said['consent_required'] == 'public_exposure'
    assert (said['success'], said['ok']) == (False, False)
    assert 'create_social_post' in said['error']


# ── post_to_channel's answers that cannot be done ───────────────────────
def test_a_channel_with_no_catalog_entry_is_refused(executor, tool_log, world):
    said = _refusal(_call(executor, 'post_to_channel', channel='linkedin',
                          content='hello'),
                    'post_to_channel', 'no_such_channel', RETRY_AFTER_FIX,
                    tool_log)
    assert said['sent'] is False and 'post_to_channel_via_browser' in said['error']


def test_a_channel_where_no_destination_can_be_used_is_refused(
        executor, tool_log, world):
    said = _refusal(_call(executor, 'post_to_channel', channel='signal',
                          content='hello'),
                    'post_to_channel', 'cannot_post_here', RETRY_AFTER_FIX,
                    tool_log)
    assert said['cannot_post_here'] is True and said['needs_owner'] is False
    assert world.cards == [] and world.wired == []


def test_a_channel_no_typed_value_could_start_is_refused(
        executor, tool_log, world):
    said = _refusal(_call(executor, 'post_to_channel', channel='twitter',
                          content='hello'),
                    'post_to_channel', 'cannot_connect_here', _NO_CALL_CAN_FIX,
                    tool_log)
    assert said['cannot_connect_here'] is True
    assert 'post_to_channel_via_browser' in said['next']


def test_a_node_with_no_owner_to_connect_for_is_refused(
        executor, tool_log, world, monkeypatch):
    monkeypatch.delenv('HEVOLVE_OWNER_USER_ID')
    said = _refusal(_call(executor, 'post_to_channel', channel='telegram',
                          content='hello'),
                    'post_to_channel', 'no_owner', _NO_CALL_CAN_FIX, tool_log)
    assert said['needs_owner'] is True and 'no owner' in said['error']


def test_a_channel_last_connected_another_way_is_refused(
        executor, tool_log, world):
    from integrations.channels.base import ChannelStatus
    post = _marketing_funcs()['post_to_channel']
    _owner_enters(TOKEN)
    post('telegram', 'hello')                        # A is tried...
    _watch_ends(world, connected=False)              # ...and refused
    _register_another_way(OTHER)                     # B, another way
    _watch_ends(world, connected=True)
    world.registry.register(_Adapter('telegram', status=ChannelStatus.DISCONNECTED))
    tool_log.clear()
    said = _refusal(_call(executor, 'post_to_channel', channel='telegram',
                          content='hello'),
                    'post_to_channel', 'connected_elsewhere', _NO_CALL_CAN_FIX,
                    tool_log)
    assert said['connected_elsewhere'] is True and said['needs_owner'] is False
    assert world.wired == [('telegram', TOKEN), ('telegram', OTHER)]


def test_a_channel_that_could_not_be_started_here_is_refused(
        executor, tool_log, world, monkeypatch):
    from integrations.social import api_channels
    monkeypatch.setattr(api_channels, '_wire_live_adapter',
                        lambda ch, cred: world.wired.append((ch, cred))
                        or {'success': False,
                            'error': 'the channel loop is not running'})
    _owner_enters(TOKEN)
    said = _refusal(_call(executor, 'post_to_channel', channel='telegram',
                          content='hello'),
                    'post_to_channel', 'cannot_connect_here', _NO_CALL_CAN_FIX,
                    tool_log)
    assert 'the channel loop is not running' in said['register_channel']
    assert TOKEN not in json.dumps(said)


def test_no_destination_and_no_owner_to_ask_is_refused(
        executor, tool_log, world, monkeypatch):
    monkeypatch.delenv('HEVOLVE_OWNER_USER_ID')
    world.registry.register(_Adapter('telegram'))
    said = _refusal(_call(executor, 'post_to_channel', channel='telegram',
                          content='hello'),
                    'post_to_channel', 'no_owner', _NO_CALL_CAN_FIX, tool_log)
    assert 'announcement destination' in said['error'] and said['needs_owner'] is True


def test_no_destination_and_a_card_that_could_not_be_shown_is_refused(
        executor, tool_log, world, monkeypatch):
    from integrations.agent_engine import liquid_ui_service
    monkeypatch.setattr(liquid_ui_service, 'push_agent_ui',
                        lambda agent_id, card, user_id=None: False)
    tg = _Adapter('telegram')
    world.registry.register(tg)
    said = _refusal(_call(executor, 'post_to_channel', channel='telegram',
                          content='hello'),
                    'post_to_channel', 'owner_not_asked', _NO_CALL_CAN_FIX,
                    tool_log)
    assert 'not_shown' in said['error'] and tg.sent == []


def test_media_that_cannot_be_attached_is_refused(
        executor, tool_log, world, tmp_path, monkeypatch):
    outside = tmp_path / 'secret.png'
    outside.write_bytes(b'\x00')
    data = tmp_path / 'data'
    data.mkdir()
    monkeypatch.setattr('core.platform_paths.get_data_dir', lambda: str(data))
    tg = _Adapter('telegram')
    world.registry.register(tg)
    _destination(world, 'telegram', '-1001')
    said = _refusal(_call(executor, 'post_to_channel', channel='telegram',
                          content='demo', media_url=str(outside)),
                    'post_to_channel', 'media_not_sendable', RETRY_AFTER_FIX,
                    tool_log)
    assert tg.sent == [] and 'data folder' in said['error']


def test_a_post_while_the_channel_loop_is_down_is_refused(
        executor, tool_log, world):
    tg = _Adapter('telegram')
    world.registry.register(tg)
    _destination(world, 'telegram', '-1001')
    world.integration._loop = None
    said = _refusal(_call(executor, 'post_to_channel', channel='telegram',
                          content='hello'),
                    'post_to_channel', 'adapters_not_running', _NO_CALL_CAN_FIX,
                    tool_log)
    assert tg.sent == [] and (said['success'], said['sent']) == (False, False)


def test_a_post_the_channel_refuses_is_refused(executor, tool_log, world):
    from integrations.channels.base import SendResult
    tg = _Adapter('telegram', SendResult(success=False, error='chat not found'))
    world.registry.register(tg)
    _destination(world, 'telegram', '-1001')
    said = _refusal(_call(executor, 'post_to_channel', channel='telegram',
                          content='hello'),
                    'post_to_channel', 'channel_refused', RETRY_AFTER_FIX,
                    tool_log)
    assert len(tg.sent) == 1 and (said['success'], said['sent']) == (False, False)
    assert said['posts'] == [{'chat_id': '-1001', 'sent': False,
                              'message_id': None, 'error': 'chat not found'}]


# ── publish_to_instagram_feed's answers that cannot be done ─────────────
def test_a_feed_post_with_no_media_url_is_refused(
        executor, tool_log, monkeypatch):
    _consent_granted(monkeypatch)
    said = _refusal(_call(executor, 'publish_to_instagram_feed', media_url=''),
                    'publish_to_instagram_feed', 'media_url_missing',
                    RETRY_AFTER_FIX, tool_log)
    assert said['success'] is False and 'media_url' in said['error']


class _RefusingInstagram(_Instagram):
    async def publish_photo(self, url, caption):
        from integrations.channels.base import SendResult
        self.calls.append(('photo', url))
        return SendResult(success=False,
                          error='The image could not be downloaded')


def test_a_feed_post_instagram_refuses_is_refused(executor, tool_log, world):
    ig = _RefusingInstagram()
    world.registry.register(ig)
    said = _refusal(_call(executor, 'publish_to_instagram_feed',
                          media_url='https://cdn.example/a.jpg', caption='c'),
                    'publish_to_instagram_feed', 'instagram_refused',
                    RETRY_AFTER_FIX, tool_log)
    assert ig.calls == [('photo', 'https://cdn.example/a.jpg')]
    assert (said['success'], said['kind'], said['error']) == (
        False, 'photo', 'The image could not be downloaded')


# ── record_demo_video: the recorder made no video ───────────────────────
def test_a_demo_with_no_video_encoder_is_refused(
        executor, tool_log, monkeypatch):
    monkeypatch.setitem(sys.modules, 'imageio', None)
    monkeypatch.setitem(sys.modules, 'imageio.v2', None)
    said = _refusal(_call(executor, 'record_demo_video', duration_s=2, fps=5),
                    'record_demo_video', 'no_video_made', _NO_CALL_CAN_FIX,
                    tool_log)
    assert said['ok'] is False and 'imageio not available' in said['error']


def test_a_demo_with_no_screen_capture_is_refused(
        executor, tool_log, monkeypatch, tmp_path):
    from integrations.remote_desktop import frame_capture
    monkeypatch.setattr(frame_capture.FrameCapture, 'capture_frame',
                        lambda self: None)
    monkeypatch.setattr('core.platform_paths.get_data_dir',
                        lambda: str(tmp_path))
    said = _refusal(_call(executor, 'record_demo_video', duration_s=2, fps=5),
                    'record_demo_video', 'no_video_made', _NO_CALL_CAN_FIX,
                    tool_log)
    assert said['ok'] is False and 'no frames captured' in said['error']


# ── post_to_channel_via_browser: the poster's answers ───────────────────
@pytest.mark.parametrize('channel,code', [
    ('myspace', 'no_such_platform'),     # no intent for it
    ('whatsapp', 'no_web_composer'),     # an intent with no web composer
])
def test_a_browser_post_the_poster_cannot_make_is_refused(
        executor, tool_log, monkeypatch, channel, code):
    _consent_granted(monkeypatch)
    driven = _browser_loop(monkeypatch, {'status': 'success'})
    said = _refusal(_call(executor, 'post_to_channel_via_browser',
                          channel=channel, content='hi'),
                    'post_to_channel_via_browser', code, RETRY_AFTER_FIX,
                    tool_log)
    assert driven == [] and said['ok'] is False and said['platform'] == channel


def test_a_browser_post_whose_loop_raises_is_one_failed_call(
        executor, tool_log, monkeypatch):
    # The loop's raise is not caught a second time in the poster (review
    # rv_d2f F1): it reaches the executor's one catch like any other raise.
    _consent_granted(monkeypatch)
    driven = _browser_loop(monkeypatch,
                           RuntimeError('the browser could not be started'))
    reply = _call(executor, 'post_to_channel_via_browser',
                  channel='twitter', content='hi')
    assert len(driven) == 1                  # the browser was driven once
    assert reply.startswith(
        'Error: the post_to_channel_via_browser call could not be done: it '
        'raised RuntimeError: the browser could not be started'), reply
    assert tool_reply_failed(reply), reply
    _one_error_record(tool_log, 'post_to_channel_via_browser')


def test_a_browser_post_the_loop_did_not_finish_is_refused(
        executor, tool_log, monkeypatch):
    _consent_granted(monkeypatch)
    driven = _browser_loop(monkeypatch, {'status': 'max_iterations',
                                         'extracted_responses': ['typed']})
    said = _refusal(_call(executor, 'post_to_channel_via_browser',
                          channel='twitter', content='hi'),
                    'post_to_channel_via_browser', 'not_published',
                    RETRY_LATER, tool_log)
    assert len(driven) == 1 and said['ok'] is False
    # The loop's own word is kept: the refusal's status took its key.
    assert (said['browser_status'], said['detail']) == ('max_iterations', ['typed'])
