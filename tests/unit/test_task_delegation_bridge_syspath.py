"""
task_delegation_bridge must not push its own root to the front of sys.path.

In an installed build the module lives in <site-packages>/integrations/
internal_comm/, so its "repo root" is site-packages itself.  It used to run
``sys.path.insert(0, _ROOT)`` unconditionally at import.  In the frozen Nunba
app (Python 3.11) that root is python-embed's site-packages (Python 3.12), so
the insert put cp312 packages ahead of the app's own: ``import uuid_utils``
bound the cp312 build, langchain_core failed to import, and /chat failed
with "CustomGPT() takes no arguments" (Nunba logs, 2026-10-01, with
python-embed at sys.path[0] and again at [5]).
"""
import importlib
import importlib.util
import os
import sys

import pytest

MODULE = 'integrations.internal_comm.task_delegation_bridge'


@pytest.fixture
def bridge_module():
    mod = importlib.import_module(MODULE)
    saved = list(sys.path)
    yield mod
    sys.path[:] = saved


def _norm(p):
    return os.path.normcase(os.path.abspath(p))


def test_root_already_on_path_is_not_moved_to_the_front(bridge_module):
    root = bridge_module._ROOT
    # Installed layout: the root (site-packages) is already on sys.path, last.
    sys.path[:] = [p for p in sys.path if _norm(p) != _norm(root)] + [root]
    front = sys.path[0]

    importlib.reload(bridge_module)

    assert sys.path[0] == front
    assert sum(_norm(p) == _norm(root) for p in sys.path) == 1


def test_same_root_spelled_differently_is_not_added_again(bridge_module):
    root = bridge_module._ROOT
    variant = root.swapcase() if os.name == 'nt' else root + os.sep
    sys.path[:] = [p for p in sys.path if _norm(p) != _norm(root)] + [variant]

    importlib.reload(bridge_module)

    assert sum(_norm(p) == _norm(root) for p in sys.path) == 1


def test_bare_source_checkout_still_gets_the_root(bridge_module):
    root = bridge_module._ROOT
    sys.path[:] = [p for p in sys.path if _norm(p) != _norm(root)]
    # The module and its imports are already loaded, so reload only re-runs
    # the path logic at the top of the module.
    importlib.reload(bridge_module)

    assert _norm(sys.path[0]) == _norm(root)


def test_the_vendored_ledger_goes_behind_the_root_not_ahead_of_it(
        bridge_module, monkeypatch):
    """Review of #142 (20 Nov, measured): with the root already last on
    sys.path, the bridge no longer re-inserts it, and core/__init__ put
    agent-ledger-opensource at index 0, so find_spec('tests') resolved to
    the vendored checkout's tests/ instead of HARTOS's."""
    import core
    vendored = os.path.join(bridge_module._ROOT, 'agent-ledger-opensource')
    if not os.path.isdir(vendored):
        pytest.skip('no vendored agent-ledger-opensource in this checkout')
    root = bridge_module._ROOT
    sys.path[:] = [p for p in sys.path
                   if _norm(p) not in (_norm(root), _norm(vendored))] + [root]
    monkeypatch.setattr(importlib.util, 'find_spec', lambda name: None)

    core._ensure_vendored_agent_ledger()
    importlib.reload(bridge_module)

    assert _norm(sys.path[-1]) == _norm(vendored), sys.path[-3:]
    assert sys.path.index(vendored) > [_norm(p) for p in sys.path].index(_norm(root))


def test_the_bridge_never_writes_the_vendored_ledger_path_itself(bridge_module):
    """core/__init__.py is the one writer of agent-ledger-opensource on
    sys.path.  The bridge used to insert it at index 0 too, and where
    agent_ledger is importable anyway (installed editable, so core adds
    nothing) that put the vendored checkout's `tests/` ahead of HARTOS's
    (review of #142, measured: find_spec('tests') resolved there)."""
    vendored = os.path.join(bridge_module._ROOT, 'agent-ledger-opensource')
    sys.path[:] = [p for p in sys.path if _norm(p) != _norm(vendored)]

    importlib.reload(bridge_module)

    assert all(_norm(p) != _norm(vendored) for p in sys.path), sys.path[:3]
