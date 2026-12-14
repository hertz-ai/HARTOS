"""The two live-check scripts share ONE preflight.

scripts/verify_agentic_after_restart.py and scripts/agent_tool_harness.py
both check that the app and the llama servers answer before they drive /chat.
They used to carry two copies of that check with opposite port rules: the
verify script failed when the draft server (:8081) was down and never minded
:8080; the harness failed when :8080 was down and treated :8081 as optional.

There is now one ``preflight`` (in the verify script); each caller names the
ports its own run needs.  These tests drive the real function with the HTTP
boundary replaced and assert the verdict each caller gets.
"""
import os
import sys
import urllib.error

_SCRIPTS = os.path.join(
    os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
    'scripts')
if _SCRIPTS not in sys.path:
    sys.path.insert(0, _SCRIPTS)

import verify_agentic_after_restart as base  # noqa: E402


class _Reply:
    status = 200

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def _boundary(monkeypatch, down=()):
    """Every URL answers 200 except those on the ports in `down`."""
    asked = []

    def urlopen(url, timeout=None):
        asked.append(url)
        for port in down:
            if ':%d/' % port in url:
                raise urllib.error.URLError('connection refused')
        return _Reply()

    monkeypatch.setattr(base.urllib.request, 'urlopen', urlopen)
    return asked


def test_the_verify_script_still_needs_the_draft_server(monkeypatch, capsys):
    _boundary(monkeypatch, down=(8081,))
    assert base.preflight() is False
    assert 'reuse needs :8081' in capsys.readouterr().out


def test_the_verify_script_does_not_need_the_main_server(monkeypatch):
    _boundary(monkeypatch, down=(8080,))
    assert base.preflight() is True


def test_a_run_that_needs_the_main_server_fails_without_it(monkeypatch):
    _boundary(monkeypatch, down=(8080,))
    assert base.preflight(required=(8080,)) is False


def test_a_run_that_needs_the_main_server_does_not_need_the_draft(monkeypatch, capsys):
    _boundary(monkeypatch, down=(8081,))
    assert base.preflight(required=(8080,)) is True
    assert 'optional' in capsys.readouterr().out


def test_an_unreachable_app_fails_before_any_port_is_asked(monkeypatch):
    asked = _boundary(monkeypatch, down=(5000,))
    assert base.preflight() is False
    assert len(asked) == 1 and '/backend/health' in asked[0]


def test_the_harness_asks_the_one_preflight_for_the_main_server(monkeypatch):
    import agent_tool_harness as harness

    calls = []

    def preflight(**kw):
        calls.append(kw)
        return False

    monkeypatch.setattr(harness.base, 'preflight', preflight)
    monkeypatch.setattr(sys, 'argv', ['agent_tool_harness.py'])
    assert harness.main() == 1
    assert calls == [{'required': (8080,)}]
    assert not hasattr(harness, 'preflight')
