"""The GPT2TokenizerFast pre-bind: one implementation, right on transformers 4 and 5.

core/_transformers_lazy_guard binds GPT2TokenizerFast into
transformers.__dict__ before anything asks for it, so the lazy-module
__getattr__ recursion it documents never runs.  Since main's 5d5c17dda it
installs its guards when transformers loads (never by importing it), and
hart_intelligence_entry calls the same functions by their public names.

Two things went wrong with the earlier copies (review of HARTOS #142):

* transformers 5 dropped the *_fast modules, so the import they relied on
  failed and every boot logged, with a traceback:

      hart_intelligence_entry - WARNING - transformers GPT2 tokenizer defang
      skipped (symbol absent/moved)
      ModuleNotFoundError: No module named
          'transformers.models.gpt2.tokenization_gpt2_fast'

  (installed Nunba, transformers 5.1.0, 2026-10-22).  On 5.1.0
  `from transformers import GPT2TokenizerFast` returns
  transformers.models.gpt2.tokenization_gpt2.GPT2Tokenizer, so that is the
  class to bind there.
* a fallback on ANY ImportError would hide a broken install: on transformers
  4.x the _fast module imports `tokenizers` at the top, so a missing or
  wrong-ABI `tokenizers` must not bind the SLOW tokenizer under the fast name.

These run the REAL function against a fake transformers package laid out like
each major version.  The install-when-transformers-loads behaviour itself is
tested by tests/unit/test_transformers_guard_installs_when_it_loads.py.
"""
import ast
import importlib.util
import logging
import os
import sys
import types

import pytest

_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__))))
_ENTRY = os.path.join(_ROOT, 'hart_intelligence_entry.py')
_GUARD = os.path.join(_ROOT, 'core', '_transformers_lazy_guard.py')
_FAST = 'transformers.models.gpt2.tokenization_gpt2_fast'
_SLOW = 'transformers.models.gpt2.tokenization_gpt2'


def _package(name):
    mod = types.ModuleType(name)
    mod.__path__ = []
    return mod


def _fake_transformers(monkeypatch, *, has_fast_module, fast_import_error=None):
    """A transformers laid out like 4.x (has_fast_module) or 5.x.

    fast_import_error: an exception the 4.x _fast module raises when imported
    (what a missing / wrong-ABI `tokenizers` does at its top).
    """
    class GPT2Tokenizer:
        pass

    class GPT2TokenizerFast:
        pass

    tf = _package('transformers')
    slow = types.ModuleType(_SLOW)
    slow.GPT2Tokenizer = GPT2Tokenizer
    mods = {'transformers': tf,
            'transformers.models': _package('transformers.models'),
            'transformers.models.gpt2': _package('transformers.models.gpt2'),
            _SLOW: slow}
    monkeypatch.delitem(sys.modules, _FAST, raising=False)
    # A real transformers imported earlier in the session leaves its
    # submodules behind (transformers.utils among them); the fake has none,
    # or the guards would find and patch the real _LazyModule.
    for name in [n for n in sys.modules if n.startswith('transformers.')]:
        monkeypatch.delitem(sys.modules, name, raising=False)
    if has_fast_module:
        fast = types.ModuleType(_FAST)
        fast.GPT2TokenizerFast = GPT2TokenizerFast
        mods[_FAST] = fast
    for name, mod in mods.items():
        monkeypatch.setitem(sys.modules, name, mod)
    if fast_import_error is not None:
        class _Boom:
            def find_spec(self, name, path=None, target=None):
                if name == _FAST:
                    raise fast_import_error
        monkeypatch.setattr(sys, 'meta_path', [_Boom()] + list(sys.meta_path))
    return tf, GPT2Tokenizer, GPT2TokenizerFast


def _load_guard(monkeypatch, name='hartos_lazy_guard_under_test'):
    """The guard module, loaded by path (`import core` pulls in all of
    HARTOS).  sys.meta_path is a copy for the test: with no transformers
    loaded, loading the guard puts its waiting entry there."""
    monkeypatch.setattr(sys, 'meta_path', list(sys.meta_path))
    spec = importlib.util.spec_from_file_location(name, _GUARD)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _bind(tf, guard):
    tf.__dict__.pop('GPT2TokenizerFast', None)
    guard.bind_gpt2_tokenizer_fast()


def test_transformers5_binds_the_class_5_itself_answers_with(monkeypatch, caplog):
    tf, slow_cls, _ = _fake_transformers(monkeypatch, has_fast_module=False)
    with caplog.at_level(logging.WARNING):
        guard = _load_guard(monkeypatch)   # installs both guards
        _bind(tf, guard)
    assert tf.__dict__.get('GPT2TokenizerFast') is slow_cls
    # The fake package has no transformers.utils, which is what a moved
    # import_utils looks like, so the re-entry guard logs when the guard
    # loads; the bind must not.
    assert '_LazyModule re-entry defang skipped' in caplog.text
    assert 'GPT2 tokenizer defang skipped' not in caplog.text


def test_transformers4_still_binds_the_fast_class(monkeypatch, caplog):
    tf, _, fast_cls = _fake_transformers(monkeypatch, has_fast_module=True)
    with caplog.at_level(logging.WARNING):
        guard = _load_guard(monkeypatch)   # installs both guards
        _bind(tf, guard)
    assert tf.__dict__.get('GPT2TokenizerFast') is fast_cls
    # The fake package has no transformers.utils, which is what a moved
    # import_utils looks like, so the re-entry guard logs when the guard
    # loads; the bind must not.
    assert '_LazyModule re-entry defang skipped' in caplog.text
    assert 'GPT2 tokenizer defang skipped' not in caplog.text


def test_a_transformers_5_already_loaded_is_bound_when_the_guard_loads(monkeypatch):
    """transformers loaded before the guard: _guard_when_transformers_loads
    installs the guards at once, and on 5.x that binds the 5.x class."""
    tf, slow_cls, _ = _fake_transformers(monkeypatch, has_fast_module=False)
    _load_guard(monkeypatch)
    assert tf.__dict__.get('GPT2TokenizerFast') is slow_cls


def test_missing_tokenizers_on_4x_is_not_papered_over_with_the_slow_class(
        monkeypatch, caplog):
    """The _fast module IS there; importing it failed on `tokenizers`."""
    tf, _, _ = _fake_transformers(
        monkeypatch, has_fast_module=False,
        fast_import_error=ModuleNotFoundError(
            "No module named 'tokenizers'", name='tokenizers'))
    with caplog.at_level(logging.WARNING):
        guard = _load_guard(monkeypatch)   # installs both guards
        _bind(tf, guard)
    assert 'GPT2TokenizerFast' not in tf.__dict__
    assert 'GPT2 tokenizer defang skipped' in caplog.text
    assert 'tokenizers' in caplog.text


def test_wrong_abi_tokenizers_on_4x_is_logged_not_swallowed(monkeypatch, caplog):
    tf, _, _ = _fake_transformers(
        monkeypatch, has_fast_module=False,
        fast_import_error=ImportError('DLL load failed while importing tokenizers'))
    with caplog.at_level(logging.WARNING):
        guard = _load_guard(monkeypatch)   # installs both guards
        _bind(tf, guard)
    assert 'GPT2TokenizerFast' not in tf.__dict__
    assert 'GPT2 tokenizer defang skipped' in caplog.text


def test_an_existing_binding_is_left_alone(monkeypatch):
    tf, _, _ = _fake_transformers(monkeypatch, has_fast_module=True)
    guard = _load_guard(monkeypatch)
    sentinel = object()
    tf.__dict__['GPT2TokenizerFast'] = sentinel
    guard.bind_gpt2_tokenizer_fast()
    assert tf.__dict__['GPT2TokenizerFast'] is sentinel


def test_no_transformers_is_not_a_fault(monkeypatch, caplog):
    """Nothing to bind is not "skipped, symbol moved": HARTOS imports on
    hosts without transformers, so it must not warn."""
    monkeypatch.setitem(sys.modules, 'transformers', None)
    with caplog.at_level(logging.WARNING):
        guard = _load_guard(monkeypatch)
        guard.bind_gpt2_tokenizer_fast()
        guard.install_lazy_module_reentry_guard()
    assert 'defang skipped' not in caplog.text


@pytest.mark.parametrize('error', [
    KeyError('Name'),                  # corrupt dist-info (observed 2026-04-26)
    RuntimeError('transformers blew up while importing'),
    ImportError('cannot import name x from y'),
])
def test_a_transformers_that_raises_on_import_is_logged_never_raised(
        monkeypatch, caplog, error):
    """bind_gpt2_tokenizer_fast runs inside the import of transformers
    (_GuardAfterLoad) and from the entry module and Nunba; a corrupt
    dist-info makes `import transformers` raise KeyError('Name').  Logged,
    never raised."""
    monkeypatch.delitem(sys.modules, 'transformers', raising=False)
    guard = _load_guard(monkeypatch)
    guard._waiting.done = True   # the import below is this test's, unwrapped

    class _Boom:
        def find_spec(self, name, path=None, target=None):
            if name == 'transformers':
                raise error

    sys.meta_path.insert(0, _Boom())
    with caplog.at_level(logging.WARNING):
        guard.bind_gpt2_tokenizer_fast()
    assert 'GPT2 tokenizer defang skipped' in caplog.text


def test_the_public_names_are_the_guards_own_functions():
    """One implementation under two names: the private ones _install_guards
    and main's tests use, the public ones the entry module and Nunba call."""
    spec = importlib.util.spec_from_file_location('hartos_lazy_guard_names', _GUARD)
    mod = importlib.util.module_from_spec(spec)
    saved = list(sys.meta_path)
    try:
        spec.loader.exec_module(mod)
    finally:
        sys.meta_path[:] = saved
    assert mod.bind_gpt2_tokenizer_fast is mod._install_gpt2_direct_bind
    assert mod.install_lazy_module_reentry_guard is mod._install_lazy_module_reentry_guard


def _entry_source():
    with open(_ENTRY, encoding='utf-8') as fh:
        return fh.read()


def test_source_guard_the_entry_module_has_no_second_gpt2_bind():
    """One implementation: hart_intelligence_entry calls the guard's."""
    src = _entry_source()
    tree = ast.parse(src)
    inline = [n for n in tree.body if isinstance(n, ast.Try)
              and "'GPT2TokenizerFast'" in (ast.get_source_segment(src, n) or '')]
    assert inline == [], 'the entry module re-implements the GPT2 pre-bind'
    assert 'from core._transformers_lazy_guard import bind_gpt2_tokenizer_fast' in src
    assert 'bind_gpt2_tokenizer_fast()' in src


def test_source_guard_the_entry_module_has_no_second_reentry_guard():
    """hart_intelligence_entry calls the guard's function instead of carrying
    its own patch of _LazyModule.__getattr__ (review of HARTOS #142)."""
    src = _entry_source()
    patched = [n.lineno for n in ast.walk(ast.parse(src))
               if isinstance(n, ast.Assign) and any(
                   isinstance(t, ast.Attribute) and t.attr == '__getattr__'
                   for t in n.targets)]
    assert patched == [], f'the entry module patches __getattr__ itself at {patched}'
    assert 'install_lazy_module_reentry_guard()' in src


def test_the_real_transformers_answers_with_what_we_bind():
    """Pins the measured fact the 5.x branch relies on, where 5.x is installed.

    The version is read from the installed metadata, so a 4.x host skips
    without importing transformers and torch into this test session.  The
    check runs in a fresh, isolated interpreter that never loads the guard,
    so it reads what transformers itself answers, not the guard's own
    binding (review of 6974f735)."""
    import subprocess
    from importlib import metadata
    try:
        version = metadata.version('transformers')
    except metadata.PackageNotFoundError:
        pytest.skip('transformers is not installed here')
    if int(version.split('.')[0]) < 5:
        pytest.skip('transformers 4.x still ships tokenization_gpt2_fast')
    probe = '; '.join([
        'from transformers import GPT2TokenizerFast',
        'from transformers.models.gpt2.tokenization_gpt2 import GPT2Tokenizer',
        'print(GPT2TokenizerFast is GPT2Tokenizer)',
    ])
    done = subprocess.run([sys.executable, '-I', '-c', probe],
                          capture_output=True, text=True, timeout=600)
    if done.returncode != 0:
        pytest.skip(f'transformers does not import here: {done.stderr[-300:]}')
    assert done.stdout.strip().splitlines()[-1] == 'True'
