"""A server started as ``python hart_intelligence_entry.py`` can push.

The cloud container starts HARTOS that way (Dockerfile CMD), so the entry
module is ``__main__`` and is under neither name safe_hartos_attr looked for.
Every lookup missed: on 2026-12-21 the cloud answered a phone's kept message
and dropped it ("publish_agent_message: HARTOS publish_async unresolvable;
... not delivered").  A server that loads HARTOS by its name (Nunba desktop)
reads it as before.
"""
import sys
import types

import pytest

from core import safe_hartos_attr as sha


def _module(name, file=None, **attrs):
    mod = types.ModuleType(name)
    if file is not None:
        mod.__file__ = file
    for key, value in attrs.items():
        setattr(mod, key, value)
    return mod


@pytest.fixture
def no_hartos(monkeypatch):
    """No HARTOS module loaded under its names; __main__ set by each test."""
    monkeypatch.delitem(sys.modules, sha._FACADE, raising=False)
    monkeypatch.delitem(sys.modules, sha._ENTRY, raising=False)
    sha.reset_log_dedup() if hasattr(sha, 'reset_log_dedup') else None
    return monkeypatch


def test_the_entry_run_as_a_script_is_read(no_hartos):
    publish = object()
    no_hartos.setitem(sys.modules, '__main__', _module(
        '__main__', '/app/hart_intelligence_entry.py', publish_async=publish))
    assert sha.safe_hartos_attr('publish_async') is publish


def test_another_script_is_not_read_as_hartos(no_hartos):
    no_hartos.setitem(sys.modules, '__main__', _module(
        '__main__', '/usr/bin/pytest', publish_async=object()))
    assert sha.safe_hartos_attr('publish_async') is None
    assert sha.safe_hartos_attr('publish_async', 'missing') == 'missing'


def test_a_main_with_no_file_is_not_read(no_hartos):
    no_hartos.setitem(sys.modules, '__main__', _module('__main__', publish_async=object()))
    assert sha.safe_hartos_attr('publish_async') is None


def test_hartos_loaded_by_its_name_wins_as_before(no_hartos):
    """Nunba desktop: the module loaded by name is read, whatever __main__ is."""
    by_name, by_script = object(), object()
    no_hartos.setitem(sys.modules, sha._ENTRY, _module(sha._ENTRY, publish_async=by_name))
    no_hartos.setitem(sys.modules, '__main__', _module(
        '__main__', '/app/hart_intelligence_entry.py', publish_async=by_script))
    assert sha.safe_hartos_attr('publish_async') is by_name

    facade = object()
    no_hartos.setitem(sys.modules, sha._FACADE, _module(sha._FACADE, publish_async=facade))
    assert sha.safe_hartos_attr('publish_async') is facade
