"""A Connect_Channel call that raises is a failed call, answered once (D2).

THE OWNER (decision D2, 2026-12-01): a failed tool call raises once and is
caught once.  Connect_Channel (hart_intelligence_entry.
_handle_connect_channel_tool) is a LangChain tool: get_tools wraps every
tool's func with _with_tool_logging, i.e. core.tool_logging.
log_tool_execution(plain_errors=True), whose catch answers with the same
refusal_for text the autogen executor gives and writes the same one record
(log_refused_call).

WHAT WAS WRONG (HEAD e3ebac097; #370, the D2 follow-ups)
  Since c33e62684, register_channel raises what it could not do (a full
  disk saving the channel settings, a database error writing the binding).
  Connect_Channel calls it, and its own catch-all answered
  "Channel connect error: <the first 200 characters>":
    * that text does not open with "Error:", so core.constants.
      tool_reply_failed reads it as work done;
    * the wrapper saw a returned reply and logged
      "TOOL EXECUTION SUCCESS: Connect_Channel" for the failed call;
    * the error's tail past 200 characters never reached the agent.
  (The wrapper masks a returned reply too, so masking was not the gap.)

THE RULE these pin: the raise reaches the wrapper's catch.  The agent reads
refusal_for's text whole, tool_reply_failed reads it as failed, and exactly
one record names the call: "TOOL EXECUTION ERROR: Connect_Channel".  The
raise passes through register_channel's own wrapper (plain_errors False)
with no record of its own.

As test_liquid_ui_entry_emitters_reach_service.py does, the REAL function
definitions are compiled out of hart_intelligence_entry.py (AST, no text
edits) and run in a namespace holding only the module globals they read.
Every import inside them is the real module: build_channel_tool_closures'
real register_channel, the real wrapper and renderer.  Mocked are the
boundaries: the admin channel config store (its disk is full), the binding
database and the channel integration (as
test_a_channel_missing_a_component_says_so.py has them).

    python -m pytest tests/unit/test_a_channel_connect_that_raises_is_a_failed_call.py -q
"""
import ast
import logging
import os
import re
import sys
from unittest.mock import MagicMock

import pytest

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..'))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import core.tool_logging as tl  # noqa: E402
from core.constants import tool_reply_failed  # noqa: E402
# Where the social DB lives is decided once, at this import (as the channel
# test file above notes).
import integrations.social.models  # noqa: E402,F401
# The agent_logger records, without the UI emit or the real vault; shared
# with D2's own test file.
from tests.unit.test_a_tool_failure_is_raised_and_caught_once import (  # noqa: E402,F401
    tool_log)

_ENTRY = os.path.join(ROOT, 'hart_intelligence_entry.py')
_WANTED = ('_handle_connect_channel_tool', '_with_tool_logging')
_PASSWORD = 'pw-secret-1'


class _ThreadLocal:
    def get_user_id(self):
        return 'owner-1'

    def get_prompt_id(self):
        return 'p-1'


def _connect_channel_tool():
    """Connect_Channel as get_tools hands it to the LangChain agent:
    _with_tool_logging(_handle_connect_channel_tool, 'Connect_Channel')."""
    tree = ast.parse(open(_ENTRY, encoding='utf-8').read())
    defs = [n for n in tree.body
            if isinstance(n, ast.FunctionDef) and n.name in _WANTED]
    assert sorted(d.name for d in defs) == sorted(_WANTED)
    ns = {'thread_local_data': _ThreadLocal(), 're': re,
          'logger': logging.getLogger('test.entry'), 'logging': logging}
    exec(compile(ast.Module(body=defs, type_ignores=[]), _ENTRY, 'exec'), ns)
    return ns['_with_tool_logging'](ns['_handle_connect_channel_tool'],
                                    'Connect_Channel')


class _FullDisk:
    """The admin channel config store on a full disk: saving it raises."""

    def __init__(self, path):
        self._channels = {}
        self._path = path

    def _save_config(self):
        raise OSError(28, 'No space left on device', self._path)


def _records_of(records, tool):
    """The records that name ``tool``'s call: refused, error or success."""
    heads = (f'[TOOL-CALL-REFUSED] {tool}:', f'TOOL EXECUTION ERROR: {tool} - ',
             f'TOOL EXECUTION SUCCESS: {tool} ')
    return [r for r in records if r.startswith(heads)]


#: A settings file in a short folder, and one nested deep enough that the
#: error passes 200 characters (the old catch-all kept only those).
_SHORT = 'D:/nunba/admin_config.json'
_DEEP = '/'.join(['D:'] + [f'nunba-data-folder-{i:02d}' for i in range(12)]
                 + ['admin_config.json'])


@pytest.mark.parametrize('path', [_SHORT, _DEEP], ids=['short', 'deep'])
def test_a_connect_whose_settings_cannot_be_saved_is_one_failed_call(
        tool_log, monkeypatch, path):
    monkeypatch.setenv('HEVOLVE_OWNER_USER_ID', 'owner-1')
    monkeypatch.setattr('integrations.channels.admin.api.get_api',
                        lambda: _FullDisk(path))

    def _no_db():
        raise RuntimeError('no db in this test')
    monkeypatch.setattr('integrations.social.models.get_db', _no_db)
    from integrations.channels.flask_integration import FlaskChannelIntegration
    integration = FlaskChannelIntegration.__new__(FlaskChannelIntegration)
    integration.registry = MagicMock()
    integration.registry.get.return_value = None
    integration.ensure_running = lambda timeout_s=5.0: (MagicMock(), False)
    monkeypatch.setattr(
        'integrations.channels.flask_integration.get_channel_integration',
        lambda: integration)

    reply = _connect_channel_tool()(
        'teams {"app_id": "app-id-1", "app_password": "%s"}' % _PASSWORD)

    error = OSError(28, 'No space left on device', path)
    assert reply == tl.refusal_for('Connect_Channel', error), reply
    assert reply.startswith(
        'Error: the Connect_Channel call could not be done: it raised OSError: '
        '[Errno 28] No space left on device'), reply
    # The whole error, its tail included, reaches the agent.
    assert path in reply, reply
    assert 'Channel connect error' not in reply and _PASSWORD not in reply
    assert tool_reply_failed(reply), reply
    # One record for the call; the raise passed register_channel's own
    # wrapper without one.
    records = _records_of(tool_log, 'Connect_Channel')
    assert len(records) == 1, tool_log
    assert records[0].startswith(
        'TOOL EXECUTION ERROR: Connect_Channel - [Errno 28] No space left on '
        'device'), records
    assert _records_of(tool_log, 'register_channel') == [], tool_log
