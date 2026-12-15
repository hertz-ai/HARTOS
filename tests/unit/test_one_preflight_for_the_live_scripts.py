"""The two live-check scripts share ONE preflight, and it asks through the
app's own probes and resolvers.

scripts/verify_agentic_after_restart.py and scripts/agent_tool_harness.py
both check that the app and the llama servers answer before they drive /chat.
They used to carry two copies of that check with opposite port rules.
867f6cdce made it one ``preflight`` where each caller names what its run
needs; the owner's rule of 12 Dec (nothing hardcoded, nothing bespoke to one
PC) and review rv_8144 then moved it onto the framework's own pieces: the app
and the llama servers are asked through core.health_probe (the one "is it
up" probe), at the URLs core.port_registry resolves, and the caller names
llama ROLES ('main', 'draft'), not port numbers.

These tests drive the real preflight with the probes and resolvers replaced.
Every test fakes the boundary first, and urlopen refuses everything, so no
test can reach a real port.
"""
import importlib
import os
import sys
import urllib.error

_SCRIPTS = os.path.join(
    os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
    'scripts')
if _SCRIPTS not in sys.path:
    sys.path.insert(0, _SCRIPTS)

import verify_agentic_after_restart as base  # noqa: E402

_MAIN = 'http://main.test/v1'
_DRAFT = 'http://draft.test/v1'


def _boundary(monkeypatch, down=(), draft=_DRAFT, app_up=True):
    """The app and the llama servers, through fakes of the canonical probes.

    ``probe_llm`` answers 'up' unless the URL's host is in ``down``;
    ``probe_nunba_flask`` answers per ``app_up``.  urlopen refuses every
    URL, so a regression that bypasses the probes fails instead of
    dialing a real port.  Returns what was asked, in order."""
    asked = []

    def probe_nunba_flask():
        asked.append('app')
        return {'port': 5123, 'status': 'up' if app_up else 'down'}

    def probe_llm(include_models=False, url=None):
        asked.append(url)
        is_down = any('//%s' % host in str(url) for host in down)
        return {'url': url, 'status': 'down' if is_down else 'up'}

    def urlopen(req, timeout=None):
        asked.append(getattr(req, 'full_url', req))
        raise urllib.error.URLError('a test never reaches a real port')

    monkeypatch.setattr(base, 'probe_nunba_flask', probe_nunba_flask)
    monkeypatch.setattr(base, 'probe_llm', probe_llm)
    monkeypatch.setattr(base, 'llama_urls', lambda: {'main': _MAIN, 'draft': draft})
    monkeypatch.setattr(base.urllib.request, 'urlopen', urlopen)
    return asked


def test_the_verify_script_still_needs_the_draft_role(monkeypatch, capsys):
    _boundary(monkeypatch, down=('draft.test',))
    assert base.preflight() is False
    assert 'reuse needs the draft role' in capsys.readouterr().out


def test_the_verify_script_does_not_need_the_main_role(monkeypatch):
    _boundary(monkeypatch, down=('main.test',))
    assert base.preflight() is True


def test_a_run_that_needs_the_main_role_fails_without_it(monkeypatch):
    _boundary(monkeypatch, down=('main.test',))
    assert base.preflight(required=('main',)) is False


def test_a_run_that_needs_the_main_role_does_not_need_the_draft(monkeypatch, capsys):
    _boundary(monkeypatch, down=('draft.test',))
    assert base.preflight(required=('main',)) is True
    assert 'optional here' in capsys.readouterr().out


def test_each_server_is_asked_once_through_the_one_probe(monkeypatch):
    asked = _boundary(monkeypatch)
    assert base.preflight() is True
    assert asked == ['app', _MAIN, _DRAFT]


def test_with_no_dedicated_draft_the_main_server_is_asked_once(monkeypatch, capsys):
    """No HEVOLVE_DRAFT_LLM_URL: the main server serves the draft role, so it
    is asked once, printed once, and the draft requirement follows it."""
    asked = _boundary(monkeypatch, draft=_MAIN)
    assert base.preflight() is True
    assert asked == ['app', _MAIN]
    assert 'main+draft' in capsys.readouterr().out


def test_with_no_dedicated_draft_a_down_main_fails_the_draft_role(monkeypatch):
    _boundary(monkeypatch, draft=_MAIN, down=('main.test',))
    assert base.preflight() is False


def test_a_role_no_resolver_names_is_never_passed(monkeypatch):
    """A misspelt role is not a role this preflight can prove, so it fails
    rather than passing unchecked."""
    _boundary(monkeypatch)
    assert base.preflight(required=('drafts',)) is False


def test_an_unreachable_app_fails_before_any_llama_is_asked(monkeypatch):
    asked = _boundary(monkeypatch, app_up=False)
    assert base.preflight() is False
    assert asked == ['app']


def test_the_harness_asks_the_one_preflight_for_the_main_role(monkeypatch):
    import agent_tool_harness as harness

    _boundary(monkeypatch)
    calls = []

    def preflight(**kw):
        calls.append(kw)
        return False

    monkeypatch.setattr(harness.base, 'preflight', preflight)
    monkeypatch.setattr(sys, 'argv', ['agent_tool_harness.py'])
    assert harness.main() == 1
    assert calls == [{'required': ('main',)}]
    assert not hasattr(harness, 'preflight')


def test_the_harness_protocol_probe_dials_the_main_role(monkeypatch):
    """P0 posts to the main llama wherever its resolver says it is."""
    import agent_tool_harness as harness

    asked = _boundary(monkeypatch)
    assert harness.probe_protocol() is None      # refused: P0 is skipped
    assert asked == [_MAIN + '/chat/completions']


def test_the_app_port_and_folders_follow_the_platform_resolvers(monkeypatch, tmp_path):
    """An operator's port and folders are honoured: nothing is this PC's.

    HART_FLASK_PORT is the port registry's override for the app's port,
    NUNBA_DATA_DIR the platform data root, NUNBA_LOG_DIR the log folder."""
    from core import platform_paths

    monkeypatch.setenv('HART_FLASK_PORT', '5123')
    monkeypatch.setenv('NUNBA_DATA_DIR', str(tmp_path / 'root'))
    monkeypatch.setenv('NUNBA_LOG_DIR', str(tmp_path / 'logs'))
    platform_paths.reset_cache()
    try:
        importlib.reload(base)
        assert base.BASE == 'http://127.0.0.1:5123'
        assert base.PROMPTS == os.path.join(str(tmp_path / 'root'), 'data', 'prompts')
        assert base.LOGS == str(tmp_path / 'logs')
    finally:
        monkeypatch.undo()
        platform_paths.reset_cache()
        importlib.reload(base)
