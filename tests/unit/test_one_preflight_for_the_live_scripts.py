"""The two live-check scripts share ONE preflight, and ask the app's own
resolvers where everything is.

scripts/verify_agentic_after_restart.py and scripts/agent_tool_harness.py
both check that the app and the llama servers answer before they drive /chat.
They used to carry two copies of that check with opposite port rules: the
verify script failed when the draft server (:8081) was down and never minded
:8080; the harness failed when :8080 was down and treated :8081 as optional.
867f6cdce made it one ``preflight`` where each caller names what its run
needs.

The owner then ruled (2026-12-11): nothing hardcoded, nothing bespoke to one
PC.  So the app's port, the llama roles, the recipe folder and the log folder
now come from the resolvers the app itself uses (core.port_registry,
core.platform_paths), and the caller names llama ROLES ('main', 'draft'), not
port numbers.  These tests drive the real functions with the HTTP boundary
and the resolvers replaced; no test reaches a real port.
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

_APP = 'http://app.test'
_MAIN = 'http://main.test/v1'
_DRAFT = 'http://draft.test/v1'


class _Reply:
    status = 200

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def _boundary(monkeypatch, down=()):
    """The app and both llama roles live on fake hosts; every URL answers
    200 except those on the hosts in `down`.  Returns the URLs asked."""
    asked = []

    def urlopen(url, timeout=None):
        url = getattr(url, 'full_url', url)
        asked.append(url)
        for host in down:
            if '//%s' % host in url:
                raise urllib.error.URLError('connection refused')
        return _Reply()

    monkeypatch.setattr(base, 'BASE', _APP)
    monkeypatch.setitem(base.LLAMA_ROLES, 'main', lambda: _MAIN)
    monkeypatch.setitem(base.LLAMA_ROLES, 'draft', lambda: _DRAFT)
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
    assert 'optional' in capsys.readouterr().out


def test_each_role_is_asked_at_the_url_its_resolver_gives(monkeypatch):
    asked = _boundary(monkeypatch)
    assert base.preflight() is True
    assert asked == [_APP + '/backend/health',
                     'http://main.test/health', 'http://draft.test/health']


def test_an_unreachable_app_fails_before_any_role_is_asked(monkeypatch):
    asked = _boundary(monkeypatch, down=('app.test',))
    assert base.preflight() is False
    assert asked == [_APP + '/backend/health']


def test_the_harness_asks_the_one_preflight_for_the_main_role(monkeypatch):
    import agent_tool_harness as harness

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

    asked = _boundary(monkeypatch, down=('main.test',))
    assert harness.probe_protocol() is None      # main down: P0 is skipped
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
