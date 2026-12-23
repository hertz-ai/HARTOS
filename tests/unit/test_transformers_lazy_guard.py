"""Behavioural tests for core._transformers_lazy_guard.

The guard patches transformers' `_LazyModule.__getattr__` so that a SAME-(module,
name) re-entry on one thread (which is exactly what `hasattr` does inside
`__getattr__`) raises AttributeError instead of recursing forever — the recursion
that otherwise hangs splash / agent_daemon / Hypercorn workers. Cross-name
recursion and normal lookups must still work, and the patch must be idempotent.

transformers is not installed in this env (the very reason the guard is
defensive), so these tests inject a FAKE `transformers.utils.import_utils`
carrying a minimal `_LazyModule` whose original `__getattr__` re-enters via
`hasattr` — proving the guard turns an infinite recursion into a clean return.
0% covered before this file.

    python -m pytest tests/unit/test_transformers_lazy_guard.py -q --noconftest
"""
from __future__ import annotations

import logging
import sys
import types

import pytest

from core import _transformers_lazy_guard as guard

_GPT2_FAST = "transformers.models.gpt2.tokenization_gpt2_fast"
_GPT2_SLOW = "transformers.models.gpt2.tokenization_gpt2"


def _make_fake_lazy_module_class():
    """A stand-in _LazyModule whose __getattr__ probes hasattr(self, name) — the
    same-name re-entry the guard must break. Without the guard this recurses
    until RecursionError; with it, the re-entry returns cleanly."""
    class FakeLazyModule:
        __name__ = "faketransformers"

        def __getattr__(self, name):
            # The real _LazyModule does a hasattr(self, name)-style probe here,
            # which re-enters __getattr__ with the SAME name.
            probed_present = hasattr(self, name)
            return ("resolved", name, probed_present)

    return FakeLazyModule


def _package(name):
    mod = types.ModuleType(name)
    mod.__path__ = []
    return mod


def _inject_fake_transformers(monkeypatch, lazy_cls=None, gpt2_cls=None,
                              gpt2_slow_cls=None, packages=False,
                              gpt2_fast_import_error=None):
    """Wire a fake transformers package tree into sys.modules so the guard's
    inline imports resolve to our stand-ins.

    gpt2_cls: the fast tokenizer, in its own ``_fast`` module (transformers 4).
    gpt2_slow_cls: the slow tokenizer, in ``tokenization_gpt2``.
    packages: ``transformers``, ``transformers.models`` and
        ``transformers.models.gpt2`` are packages, so a module missing under
        them fails with its own name, as on a real install (transformers 5
        has no ``_fast`` module at all).
    gpt2_fast_import_error: what importing the ``_fast`` module raises (a
        missing or wrong-ABI ``tokenizers`` at its top, on transformers 4).

    A real transformers imported earlier in the session leaves its
    submodules behind (transformers.utils among them); they are taken out
    first, or the guards would find and patch the real ones.
    """
    for name in [n for n in sys.modules if n.startswith("transformers.")]:
        monkeypatch.delitem(sys.modules, name, raising=False)
    tf = _package("transformers") if packages else types.ModuleType("transformers")
    monkeypatch.setitem(sys.modules, "transformers", tf)
    if packages:
        for name in ("transformers.models", "transformers.models.gpt2"):
            monkeypatch.setitem(sys.modules, name, _package(name))

    if lazy_cls is not None:
        iu = types.ModuleType("transformers.utils.import_utils")
        iu._LazyModule = lazy_cls
        utils = types.ModuleType("transformers.utils")
        utils.import_utils = iu
        tf.utils = utils
        monkeypatch.setitem(sys.modules, "transformers.utils", utils)
        monkeypatch.setitem(sys.modules, "transformers.utils.import_utils", iu)

    if gpt2_cls is not None:
        tok = types.ModuleType(_GPT2_FAST)
        tok.GPT2TokenizerFast = gpt2_cls
        monkeypatch.setitem(sys.modules, _GPT2_FAST, tok)

    if gpt2_slow_cls is not None:
        slow = types.ModuleType(_GPT2_SLOW)
        slow.GPT2Tokenizer = gpt2_slow_cls
        monkeypatch.setitem(sys.modules, _GPT2_SLOW, slow)

    if gpt2_fast_import_error is not None:
        class _FastModuleFailsToImport:
            def find_spec(self, name, path=None, target=None):
                if name == _GPT2_FAST:
                    raise gpt2_fast_import_error

        monkeypatch.setattr(
            sys, "meta_path", [_FastModuleFailsToImport()] + list(sys.meta_path))
    return tf


# ── re-entry guard ──────────────────────────────────────────────────────────
class TestReentryGuard:
    def test_same_name_reentry_no_longer_recurses(self, monkeypatch):
        Lazy = _make_fake_lazy_module_class()
        _inject_fake_transformers(monkeypatch, lazy_cls=Lazy)

        guard._install_lazy_module_reentry_guard()
        inst = Lazy()
        # Without the guard this is infinite recursion (RecursionError). With it,
        # the inner hasattr re-entry raises AttributeError -> hasattr False ->
        # the original resolves and returns.
        result = inst.some_attr
        assert result == ("resolved", "some_attr", False)

    def test_patch_marks_the_class_guarded(self, monkeypatch):
        Lazy = _make_fake_lazy_module_class()
        _inject_fake_transformers(monkeypatch, lazy_cls=Lazy)
        guard._install_lazy_module_reentry_guard()
        assert getattr(Lazy, "_hartos_reentry_guarded", False) is True

    def test_install_is_idempotent(self, monkeypatch):
        Lazy = _make_fake_lazy_module_class()
        _inject_fake_transformers(monkeypatch, lazy_cls=Lazy)
        guard._install_lazy_module_reentry_guard()
        wrapped_once = Lazy.__getattr__
        guard._install_lazy_module_reentry_guard()  # second call must no-op
        assert Lazy.__getattr__ is wrapped_once, "guard double-wrapped the method"

    def test_distinct_names_are_independent(self, monkeypatch):
        Lazy = _make_fake_lazy_module_class()
        _inject_fake_transformers(monkeypatch, lazy_cls=Lazy)
        guard._install_lazy_module_reentry_guard()
        inst = Lazy()
        # Two different names both resolve — the guard keys on (id(self), name),
        # so it never blocks a DIFFERENT attribute.
        assert inst.alpha[1] == "alpha"
        assert inst.beta[1] == "beta"

    def test_missing_lazymodule_symbol_is_logged_never_raised(self, monkeypatch, caplog):
        # transformers present but the version moved/removed _LazyModule.
        iu = types.ModuleType("transformers.utils.import_utils")
        utils = types.ModuleType("transformers.utils")
        utils.import_utils = iu
        tf = types.ModuleType("transformers")
        tf.utils = utils
        monkeypatch.setitem(sys.modules, "transformers", tf)
        monkeypatch.setitem(sys.modules, "transformers.utils", utils)
        monkeypatch.setitem(sys.modules, "transformers.utils.import_utils", iu)
        with caplog.at_level(logging.WARNING):
            guard._install_lazy_module_reentry_guard()  # must not raise
        assert "has no _LazyModule" in caplog.text

    def test_transformers_absent_is_a_noop(self, monkeypatch):
        monkeypatch.setitem(sys.modules, "transformers", None)
        # None in sys.modules makes `import transformers` raise ImportError,
        # which the guard swallows. Must not propagate.
        guard._install_lazy_module_reentry_guard()


# ── GPT2 direct-bind ────────────────────────────────────────────────────────
class TestGpt2DirectBind:
    def test_binds_gpt2_into_transformers_dict(self, monkeypatch):
        class FakeGPT2TokenizerFast:  # noqa: N801
            pass

        tf = _inject_fake_transformers(monkeypatch, gpt2_cls=FakeGPT2TokenizerFast)
        assert "GPT2TokenizerFast" not in tf.__dict__
        guard._install_gpt2_direct_bind()
        assert tf.__dict__.get("GPT2TokenizerFast") is FakeGPT2TokenizerFast

    def test_does_not_clobber_existing_binding(self, monkeypatch):
        class Real:  # noqa: N801
            pass

        class Other:  # noqa: N801
            pass

        tf = _inject_fake_transformers(monkeypatch, gpt2_cls=Other)
        tf.__dict__["GPT2TokenizerFast"] = Real  # already resolved
        guard._install_gpt2_direct_bind()
        assert tf.__dict__["GPT2TokenizerFast"] is Real, "must not overwrite"

    def test_absent_gpt2_submodule_is_a_noop(self, monkeypatch):
        # transformers present, but the gpt2 tokenizer submodule is gone.
        _inject_fake_transformers(monkeypatch)  # no gpt2 module injected
        guard._install_gpt2_direct_bind()  # must not raise

    # transformers 4 and 5, each laid out as a package tree like the real
    # one.  transformers 5 dropped the *_fast modules, and its lazy lookup
    # answers GPT2TokenizerFast with GPT2Tokenizer (measured on 5.1.0), so
    # that is the class bound there.  The slow class is bound ONLY when the
    # _fast module itself does not exist: on 4.x that module imports
    # `tokenizers` at its top, and a broken `tokenizers` must not be papered
    # over (review of HARTOS #142).

    def test_transformers5_binds_the_class_5_itself_answers_with(
            self, monkeypatch, caplog):
        class GPT2Tokenizer:
            pass

        tf = _inject_fake_transformers(
            monkeypatch, gpt2_slow_cls=GPT2Tokenizer, packages=True)
        with caplog.at_level(logging.WARNING):
            guard._install_guards()
        assert tf.__dict__.get("GPT2TokenizerFast") is GPT2Tokenizer
        # The fake package has no transformers.utils, which is what a moved
        # import_utils looks like, so the re-entry guard logs; the bind must not.
        assert "_LazyModule re-entry defang skipped" in caplog.text
        assert "GPT2 tokenizer defang skipped" not in caplog.text

    def test_transformers4_still_binds_the_fast_class(self, monkeypatch, caplog):
        class GPT2Tokenizer:
            pass

        class GPT2TokenizerFast:
            pass

        tf = _inject_fake_transformers(
            monkeypatch, gpt2_cls=GPT2TokenizerFast, gpt2_slow_cls=GPT2Tokenizer,
            packages=True)
        with caplog.at_level(logging.WARNING):
            guard._install_guards()
        assert tf.__dict__.get("GPT2TokenizerFast") is GPT2TokenizerFast
        assert "_LazyModule re-entry defang skipped" in caplog.text
        assert "GPT2 tokenizer defang skipped" not in caplog.text

    def test_a_transformers_5_already_loaded_is_bound_when_the_guard_loads(
            self, monkeypatch):
        """transformers loaded before the guard: _guard_when_transformers_loads,
        which the guard module runs on import, installs the guards at once,
        and on 5.x that binds the 5.x class."""
        class GPT2Tokenizer:
            pass

        tf = _inject_fake_transformers(
            monkeypatch, gpt2_slow_cls=GPT2Tokenizer, packages=True)
        # It marks the session's load hook done: put the hook back after.
        monkeypatch.setattr(guard._waiting, "done", guard._waiting.done)
        monkeypatch.setattr(sys, "meta_path", list(sys.meta_path))
        guard._guard_when_transformers_loads()
        assert tf.__dict__.get("GPT2TokenizerFast") is GPT2Tokenizer

    def test_missing_tokenizers_on_4x_is_not_papered_over_with_the_slow_class(
            self, monkeypatch, caplog):
        """The _fast module IS there; importing it failed on `tokenizers`."""
        class GPT2Tokenizer:
            pass

        tf = _inject_fake_transformers(
            monkeypatch, gpt2_slow_cls=GPT2Tokenizer, packages=True,
            gpt2_fast_import_error=ModuleNotFoundError(
                "No module named 'tokenizers'", name="tokenizers"))
        with caplog.at_level(logging.WARNING):
            guard._install_gpt2_direct_bind()
        assert "GPT2TokenizerFast" not in tf.__dict__
        assert "GPT2 tokenizer defang skipped" in caplog.text
        assert "tokenizers" in caplog.text

    def test_wrong_abi_tokenizers_on_4x_is_logged_not_swallowed(
            self, monkeypatch, caplog):
        class GPT2Tokenizer:
            pass

        tf = _inject_fake_transformers(
            monkeypatch, gpt2_slow_cls=GPT2Tokenizer, packages=True,
            gpt2_fast_import_error=ImportError(
                "DLL load failed while importing tokenizers"))
        with caplog.at_level(logging.WARNING):
            guard._install_gpt2_direct_bind()
        assert "GPT2TokenizerFast" not in tf.__dict__
        assert "GPT2 tokenizer defang skipped" in caplog.text
