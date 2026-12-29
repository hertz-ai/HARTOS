"""Install transformers `_LazyModule.__getattr__` recursion guards.

This module exists solely for its **import side-effect** — it patches
`transformers` to prevent the ``_LazyModule.__getattr__`` re-entry
recursion that hangs splash / agent_daemon / Hypercorn workers.

Background (carried forward verbatim from the original install site at
`hart_intelligence_entry.py:80-209`, commit a6d2dca):

The guard was originally installed at the top of HIE because HIE was
the single canonical entry point into HARTOS — anyone touching the
package went through HIE first.  That assumption broke when modules
under ``core/`` and ``integrations/`` started getting imported via
non-HIE paths (e.g. Nunba's bg_import → ``models.catalog`` →
``integrations.service_tools.model_catalog`` → ``registry`` →
``core.labeled_tool``).  Those paths now reach into `langchain.agents`
→ `transformers` BEFORE HIE has loaded the guard.

Fix: extract the guard to a tiny standalone module imported by both
``core/__init__.py`` and ``integrations/__init__.py``.  Every HARTOS
entry path now triggers the guard before any transformers attribute
access.  Patch is idempotent (``_hartos_reentry_guarded`` sentinel) so
re-import during a single interpreter session is a no-op; HIE calls the
same two functions again after its packages_distributions workaround.

Two patches, each with ONE implementation here.  hart_intelligence_entry
calls the public names (``bind_gpt2_tokenizer_fast``,
``install_lazy_module_reentry_guard``) instead of carrying its own copies
(review of HARTOS #142: three copies of the GPT2 pre-bind had drifted, and the
one that ran first had no transformers-5 branch).  Nunba's app.py carries no
copy either: it imports core before transformers loads, so this hook binds
there too (Nunba #52).

  1. GPT2TokenizerFast direct-bind.  ``transformers.__dict__`` gets
     ``GPT2TokenizerFast`` resolved to its real class so the very first
     ``from transformers import GPT2TokenizerFast`` (langchain_core
     does this transitively) is a plain dict hit, not a lazy lookup.
     transformers 5 has no ``*_fast`` modules; there the class bound is the
     one 5.x itself answers with (``GPT2Tokenizer``).

  2. ``_LazyModule.__getattr__`` re-entry guard.  Wraps the method
     with ``threading.local()`` state.  When the same ``(module, name)``
     pair is requested again on the SAME thread while the original
     lookup is still in flight (which is what ``hasattr`` does inside
     ``__getattr__``), raise ``AttributeError`` immediately.  ``hasattr``
     swallows ``AttributeError`` → returns ``False`` → caller proceeds
     without recursion.  Cross-name recursion is preserved (only the
     pathological same-name re-entry is short-circuited).

See ``memory/feedback_transformers_lazy_module_patch.md`` for the
follow-up tracking the upstream HuggingFace fix.
"""
from __future__ import annotations

import logging

_GPT2_FAST_MODULE = 'transformers.models.gpt2.tokenization_gpt2_fast'


def _transformers_absent(exc: BaseException) -> bool:
    """True when ``exc`` says transformers itself is not installed: nothing
    to bind or guard, said in one line.  Anything else (a submodule a new
    version moved, a broken dependency) is a fault, logged with its
    traceback."""
    return isinstance(exc, ImportError) and exc.name == 'transformers'


def _gpt2_tokenizer_fast_class():
    """The class `from transformers import GPT2TokenizerFast` answers with.

    transformers 4.x: the fast tokenizer has its own module.  transformers 5.x
    dropped the ``*_fast`` modules, and its lazy lookup answers
    ``GPT2TokenizerFast`` with ``GPT2Tokenizer`` (measured on 5.1.0), so that
    is the class to bind there.

    The slow class is the answer ONLY when the ``_fast`` module itself does
    not exist.  On 4.x that module imports ``tokenizers`` at its top, so a
    missing or wrong-ABI ``tokenizers`` fails the same ``import`` statement
    with a different ``ModuleNotFoundError.name`` (or a plain ImportError):
    that is a broken install, and papering over it with the slow tokenizer
    bound under the fast name would hide it.  It propagates to the caller.
    """
    try:
        from transformers.models.gpt2.tokenization_gpt2_fast import (
            GPT2TokenizerFast,
        )
        return GPT2TokenizerFast
    except ModuleNotFoundError as exc:
        if exc.name != _GPT2_FAST_MODULE:
            raise
    from transformers.models.gpt2.tokenization_gpt2 import GPT2Tokenizer
    return GPT2Tokenizer


def _install_gpt2_direct_bind() -> None:
    """Resolve `transformers.GPT2TokenizerFast` eagerly so the very first
    consumer lookup hits a populated `__dict__` instead of the lazy graph.

    Runs when transformers loads (_GuardAfterLoad), and when the entry module
    calls it by its public name ``bind_gpt2_tokenizer_fast``.
    Idempotent, and an existing binding is left alone.  transformers not being
    installed is one warning line (nothing to bind); any other failure is logged
    with its traceback and never raised: this runs inside the import of
    transformers, and a corrupt dist-info makes ``import transformers`` raise
    ``KeyError('Name')`` (observed 2026-04-26).
    """
    try:
        import transformers as _tf
    except Exception as exc:
        if _transformers_absent(exc):
            logging.getLogger(__name__).warning(
                "GPT2 tokenizer not bound: transformers is not installed")
            return
        logging.getLogger(__name__).warning(
            "transformers GPT2 tokenizer defang skipped (transformers failed "
            "to import)", exc_info=True)
        return
    try:
        if 'GPT2TokenizerFast' not in _tf.__dict__:
            _tf.__dict__['GPT2TokenizerFast'] = _gpt2_tokenizer_fast_class()
    except Exception:
        # The recursion guard below still applies, and worker threads pay the
        # lazy path once; but say so, with the cause (a broken `tokenizers`
        # install looks exactly like this).
        logging.getLogger(__name__).warning(
            "transformers GPT2 tokenizer defang skipped (symbol absent/moved)",
            exc_info=True)


def _install_lazy_module_reentry_guard() -> None:
    """Wrap `_LazyModule.__getattr__` with a threading.local re-entry guard.

    Idempotent — the sentinel `_hartos_reentry_guarded` ensures repeated
    calls in the same interpreter are no-ops.  transformers not being
    installed is one warning line; any other failure is logged with its
    traceback.  Neither is raised.
    """
    try:
        import threading

        # transformers itself first, so "not installed" is told apart from
        # "installed, but import_utils moved": with sys.modules['transformers']
        # set to None, the submodule import names the child
        # (ModuleNotFoundError name 'transformers.utils'), which would read as
        # the second case.
        import transformers  # noqa: F401
        from transformers.utils import import_utils as _tf_iu

        _LazyModule = getattr(_tf_iu, '_LazyModule', None)
        if _LazyModule is None:
            logging.getLogger(__name__).warning(
                "transformers re-entry guard not installed: transformers %s "
                "has no _LazyModule", getattr(transformers, '__version__', '?'))
            return
        if getattr(_LazyModule, '_hartos_reentry_guarded', False):
            return  # already wrapped — idempotent

        _orig_getattr = _LazyModule.__getattr__
        _resolving = threading.local()

        # Bind original + local via default args so the closure carries its
        # own references (caller's module body can be GC'd safely).
        def _hartos_guarded_getattr(
                self, name, _orig=_orig_getattr, _local=_resolving):
            in_progress = getattr(_local, 'set', None)
            if in_progress is None:
                in_progress = set()
                _local.set = in_progress
            key = (id(self), name)
            if key in in_progress:
                # Same (module, name) re-entry on this thread — `hasattr`
                # probe asking "is this bound yet?"; we're mid-resolution
                # so the answer is "not yet".  AttributeError lets
                # `hasattr` return False, which is the intended semantic.
                raise AttributeError(
                    f"module {self.__name__!r} has no attribute {name!r} "
                    f"(HARTOS re-entry guard: same-name __getattr__ "
                    f"recursion broken)"
                )
            in_progress.add(key)
            try:
                return _orig(self, name)
            finally:
                in_progress.discard(key)

        _LazyModule.__getattr__ = _hartos_guarded_getattr
        _LazyModule._hartos_reentry_guarded = True
    except Exception as exc:
        if _transformers_absent(exc):
            logging.getLogger(__name__).warning(
                "transformers re-entry guard not installed: transformers is "
                "not installed")
            return
        # Worker threads will hit the lazy path and may pay the recursion
        # once, but the GPT2TokenizerFast direct-bind above still covers the
        # common entry symbol.  Say so, with the cause.
        logging.getLogger(__name__).warning(
            "transformers _LazyModule re-entry defang skipped", exc_info=True)


# The public names: hart_intelligence_entry calls both after its
# packages_distributions workaround (it imports transformers anyway).  The
# same functions, not copies.
bind_gpt2_tokenizer_fast = _install_gpt2_direct_bind
install_lazy_module_reentry_guard = _install_lazy_module_reentry_guard


def _install_guards() -> None:
    _install_gpt2_direct_bind()
    _install_lazy_module_reentry_guard()


class _GuardAfterLoad:
    """A loader that runs the real one, then installs the guards.

    ``exec_module`` returns to the import system before any
    ``from transformers import X`` reads an attribute, so the guards are in
    place for the very first lazy lookup, as they were when this module
    imported transformers itself.  Every other loader question goes to the
    real loader, and the module's spec gets the real loader back, so nothing
    downstream (importlib.resources, pkg_resources) meets this wrapper.

    Only a load that WORKED ends the wait.  A transformers that failed to
    import (a broken install, repaired later by a runtime pip install) is
    wrapped again on the next try, so the retry is guarded too.
    """

    def __init__(self, real):
        self._real = real

    def create_module(self, spec):
        return self._real.create_module(spec)

    def exec_module(self, module):
        try:
            self._real.exec_module(module)
        finally:
            spec = getattr(module, '__spec__', None)
            if spec is not None and spec.loader is self:
                spec.loader = self._real
            if getattr(module, '__loader__', None) is self:
                module.__loader__ = self._real
        _waiting.done = True
        _install_guards()

    def __getattr__(self, name):
        return getattr(self._real, name)


class _WhenTransformersLoads:
    """A meta-path entry that answers for ``transformers`` alone: it takes
    the spec the other finders give and wraps its loader in _GuardAfterLoad.

    WHY NOT IMPORT IT HERE.  Until 2026-11-28 this module ran
    ``import transformers`` at import, to patch it.  ``core`` and
    ``integrations`` both import this module, so EVERY process that touched
    either paid for transformers and torch whether it used them or not.
    Measured on the installed build (python-embed, a fresh interpreter):
    ``import core`` took 5.7 s and 1,153 MB of committed memory, 415 MB of
    working set, against 6 MB before it; the speech-in worker (CTranslate2,
    no torch of its own) and the MCP bridge each carried that, and every
    worker start waited for it.  The guards only matter to a process that
    loads transformers, so they are installed when it does.

    THE ENTRY IS NEVER TAKEN OFF sys.meta_path.  The import system walks
    that list live and holds its lock only around each finder call: taking
    an entry out shifts every later one left, and another thread that is
    mid-walk then skips a finder (the frozen or built-in one, at this
    position), so an import of a module that exists fails.  Nunba starts
    with several threads importing at once.  When the work is done ``done``
    is set and this entry answers None for everything, which costs one
    string compare per import (review of 5d5c17dda).
    """

    def __init__(self):
        self.done = False

    def find_spec(self, fullname, path=None, target=None):
        if self.done or fullname != 'transformers':
            return None
        import sys
        for finder in list(sys.meta_path):
            if finder is self:
                continue
            find = getattr(finder, 'find_spec', None)
            if find is None:
                continue
            try:
                spec = find(fullname, path, target)
            except Exception as exc:
                logging.getLogger(__name__).warning(
                    "%r failed while looking for transformers (%s: %s); "
                    "asking the next finder", finder, type(exc).__name__, exc)
                continue
            if spec is None:
                continue
            real = spec.loader
            if real is not None and hasattr(real, 'exec_module'):
                spec.loader = _GuardAfterLoad(real)
            else:
                # A loader this wrapper cannot run through (a namespace
                # package, or a legacy load_module-only loader).  The spec goes
                # back untouched and that load is NOT guarded; the wait goes
                # on, so a real transformers imported later still is.
                logging.getLogger(__name__).warning(
                    "transformers was found with loader %r, which the "
                    "re-entry guards cannot wrap: a load through it is not "
                    "guarded", real)
            return spec
        return None


_waiting = _WhenTransformersLoads()


def _guard_when_transformers_loads() -> None:
    """Both guards now when transformers is already loaded, otherwise the
    moment it loads.  Idempotent: one meta-path entry however often called."""
    import sys
    if sys.modules.get('transformers') is not None:
        _waiting.done = True
        _install_guards()
    elif _waiting not in sys.meta_path:
        # Put in at the front, never taken out (see _WhenTransformersLoads).
        # An insert shifts later entries right: a thread mid-walk asks one
        # finder twice, which is harmless.
        sys.meta_path.insert(0, _waiting)


# Run on import — every entry path that triggers this module gets both
# guards before any transformers attribute access can fire.
_guard_when_transformers_loads()
